import asyncio
import json
import random
from dataclasses import dataclass, field
import websockets
from websockets.server import WebSocketServerProtocol

from database import Database
from api_parser import FALLBACK_MOVIES, fetch_movies_from_kp, fetch_reviews_from_kp

db = Database()


@dataclass
class Room:
    name: str
    password: str
    host: str
    max_users: int = 6
    status: str = "waiting"  # waiting | playing | blitz
    users: dict[str, WebSocketServerProtocol] = field(default_factory=dict)
    user_genres: dict[str, list[str]] = field(default_factory=dict)
    ready_users: set[str] = field(default_factory=set)
    selected_genres: list[str] = field(default_factory=list)
    genre_mode: str = "OR"   # OR | AND
    min_year: int = 0
    deck: list[dict] = field(default_factory=list)
    seen_movie_ids: set[int] = field(default_factory=set)
    swipes: dict[int, dict[str, bool]] = field(default_factory=dict)
    finished_users: set[str] = field(default_factory=set)
    matched_movies: set[int] = field(default_factory=set)
    blitz_candidates: list[dict] = field(default_factory=list)
    blitz_votes: dict[str, int] = field(default_factory=dict)

    def to_lobby_dict(self) -> dict:
        return {
            "name": self.name,
            "has_password": bool(self.password),
            "users_count": len(self.users),
            "max_users": self.max_users,
            "status": self.status,
            "host": self.host,
        }

    def to_state_dict(self) -> dict:
        participants = [
            {
                "username": u,
                "ready": u in self.ready_users,
                "is_host": u == self.host,
            }
            for u in self.users
        ]
        all_ready = len(self.users) >= 1 and len(self.ready_users) == len(self.users)
        return {
            "action": "room_state",
            "room_name": self.name,
            "host": self.host,
            "max_users": self.max_users,
            "status": self.status,
            "participants": participants,
            "ready_count": len(self.ready_users),
            "total_count": len(self.users),
            "all_ready": all_ready,
            "selected_genres": self.selected_genres,
            "genre_mode": self.genre_mode,
            "min_year": self.min_year,
        }


ROOMS: dict[str, Room] = {}
ONLINE_USERS: dict[WebSocketServerProtocol, dict] = {}


async def safe_send(ws: WebSocketServerProtocol, payload: dict):
    try:
        await ws.send(json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass


async def broadcast_room(room: Room, payload: dict):
    if not room.users:
        return
    await asyncio.gather(*(safe_send(ws, payload) for ws in list(room.users.values())))


async def broadcast_lobby_rooms():
    rooms_payload = {
        "action": "rooms_list",
        "rooms": [r.to_lobby_dict() for r in ROOMS.values()],
    }
    targets = [ws for ws, info in list(ONLINE_USERS.items()) if not info.get("room")]
    if targets:
        await asyncio.gather(*(safe_send(ws, rooms_payload) for ws in targets))


async def ensure_movies_with_reviews(room: Room, limit: int = 15) -> list[dict]:
    genres = room.selected_genres
    if not genres:
        combined = set()
        for g_list in room.user_genres.values():
            combined.update(g_list)
        genres = list(combined)

    movies = await db.get_movies_filtered(
        genres=genres,
        mode=room.genre_mode,
        min_year=room.min_year,
        exclude_ids=room.seen_movie_ids,
        limit=limit,
    )

    if len(movies) < 5:
        fetched = await fetch_movies_from_kp(genres=genres, min_year=room.min_year, limit=25)
        if fetched:
            await db.save_movies_bulk(fetched)
            movies = await db.get_movies_filtered(
                genres=genres,
                mode=room.genre_mode,
                min_year=room.min_year,
                exclude_ids=room.seen_movie_ids,
                limit=limit,
            )

    if not movies:
        # Если строгий фильтр ничего не дал — ослабляем до случайных из БД или fallback
        movies = await db.get_movies_filtered(
            genres=[],
            mode="OR",
            min_year=0,
            exclude_ids=room.seen_movie_ids,
            limit=limit,
        )
    if not movies:
        await db.save_movies_bulk(FALLBACK_MOVIES)
        movies = [m for m in FALLBACK_MOVIES if m["kp_id"] not in room.seen_movie_ids][:limit]
        if not movies:
            movies = FALLBACK_MOVIES[:]

    # Ленивая подгрузка отзывов (2 позитивных + 1 негативный) с кэшем в SQLite
    async def attach_reviews(movie: dict):
        cached = await db.get_reviews(movie["kp_id"])
        if not cached:
            cached = await fetch_reviews_from_kp(movie["kp_id"])
            await db.save_reviews(movie["kp_id"], cached)
        movie["reviews"] = cached

    await asyncio.gather(*(attach_reviews(m) for m in movies))
    return movies


async def remove_user_from_room(ws: WebSocketServerProtocol):
    info = ONLINE_USERS.get(ws)
    if not info or not info.get("room"):
        return
    room_name = info["room"]
    username = info["username"]
    info["room"] = None

    room = ROOMS.get(room_name)
    if not room:
        return

    room.users.pop(username, None)
    room.user_genres.pop(username, None)
    room.ready_users.discard(username)
    room.finished_users.discard(username)
    room.blitz_votes.pop(username, None)

    if not room.users:
        ROOMS.pop(room_name, None)
    else:
        if room.host == username:
            room.host = next(iter(room.users.keys()))
        await broadcast_room(room, room.to_state_dict())

    await broadcast_lobby_rooms()


async def handle_client(ws: WebSocketServerProtocol):
    ONLINE_USERS[ws] = {"username": None, "favorite_genres": [], "room": None}
    try:
        async for raw_msg in ws:
            try:
                data = json.loads(raw_msg)
            except json.JSONDecodeError:
                continue

            action = data.get("action")
            info = ONLINE_USERS[ws]

            if action == "register":
                ok, msg = await db.register_user(
                    data.get("username", ""),
                    data.get("password", ""),
                    data.get("favorite_genres", []),
                )
                if not ok:
                    await safe_send(ws, {"action": "error", "message": msg})
                else:
                    info["username"] = data["username"].strip()
                    info["favorite_genres"] = data.get("favorite_genres", [])
                    await safe_send(ws, {
                        "action": "auth_ok",
                        "username": info["username"],
                        "favorite_genres": info["favorite_genres"],
                    })
                    await safe_send(ws, {
                        "action": "rooms_list",
                        "rooms": [r.to_lobby_dict() for r in ROOMS.values()],
                    })

            elif action == "login":
                ok, res = await db.authenticate_user(
                    data.get("username", ""),
                    data.get("password", ""),
                )
                if not ok:
                    await safe_send(ws, {"action": "error", "message": res})
                else:
                    info["username"] = res["username"]
                    info["favorite_genres"] = res["favorite_genres"]
                    await safe_send(ws, {
                        "action": "auth_ok",
                        "username": info["username"],
                        "favorite_genres": info["favorite_genres"],
                    })
                    await safe_send(ws, {
                        "action": "rooms_list",
                        "rooms": [r.to_lobby_dict() for r in ROOMS.values()],
                    })

            elif action == "get_rooms":
                await safe_send(ws, {
                    "action": "rooms_list",
                    "rooms": [r.to_lobby_dict() for r in ROOMS.values()],
                })

            elif action == "get_matches":
                if info["username"]:
                    matches = await db.get_user_matches(info["username"])
                    await safe_send(ws, {"action": "matches_list", "matches": matches})

            elif action == "create_room":
                if not info["username"]:
                    continue
                room_name = (data.get("room_name") or "").strip()
                password = (data.get("password") or "").strip()
                max_users = max(2, min(8, int(data.get("max_users") or 6)))

                if len(room_name) < 2:
                    await safe_send(ws, {"action": "error", "message": "Название комнаты — от 2 символов."})
                    continue
                if room_name in ROOMS:
                    await safe_send(ws, {"action": "error", "message": "Комната с таким названием уже есть."})
                    continue

                await remove_user_from_room(ws)
                room = Room(
                    name=room_name,
                    password=password,
                    host=info["username"],
                    max_users=max_users,
                    selected_genres=list(info["favorite_genres"]),
                )
                room.users[info["username"]] = ws
                room.user_genres[info["username"]] = list(info["favorite_genres"])
                ROOMS[room_name] = room
                info["room"] = room_name

                await broadcast_room(room, room.to_state_dict())
                await broadcast_lobby_rooms()

            elif action == "join_room":
                if not info["username"]:
                    continue
                room_name = (data.get("room_name") or "").strip()
                password = (data.get("password") or "").strip()
                room = ROOMS.get(room_name)

                if not room:
                    await safe_send(ws, {"action": "error", "message": "Комната не найдена."})
                    continue
                if room.status != "waiting":
                    await safe_send(ws, {"action": "error", "message": "В этой комнате уже идёт подбор фильмов."})
                    continue
                if len(room.users) >= room.max_users:
                    await safe_send(ws, {"action": "error", "message": "Комната заполнена."})
                    continue
                if room.password and room.password != password:
                    await safe_send(ws, {"action": "error", "message": "Неверный пароль от комнаты."})
                    continue

                await remove_user_from_room(ws)
                room.users[info["username"]] = ws
                room.user_genres[info["username"]] = list(info["favorite_genres"])
                info["room"] = room_name

                await broadcast_room(room, room.to_state_dict())
                await broadcast_lobby_rooms()

            elif action == "leave_room":
                await remove_user_from_room(ws)
                await safe_send(ws, {"action": "left_room"})

            elif action == "update_room_filters":
                room = ROOMS.get(info.get("room") or "")
                if not room or room.host != info["username"] or room.status != "waiting":
                    continue
                room.selected_genres = data.get("genres", [])
                room.genre_mode = data.get("genre_mode", "OR")
                room.min_year = int(data.get("min_year") or 0)
                await broadcast_room(room, room.to_state_dict())

            elif action == "toggle_ready":
                room = ROOMS.get(info.get("room") or "")
                if not room or room.status != "waiting":
                    continue
                uname = info["username"]
                if uname in room.ready_users:
                    room.ready_users.remove(uname)
                else:
                    room.ready_users.add(uname)
                await broadcast_room(room, room.to_state_dict())

            elif action in ("start_session", "load_more_movies"):
                room = ROOMS.get(info.get("room") or "")
                if not room or room.host != info["username"]:
                    continue
                if action == "start_session":
                    if len(room.ready_users) != len(room.users):
                        await safe_send(ws, {"action": "error", "message": "Не все участники нажали «Готов»."})
                        continue
                    room.seen_movie_ids.clear()
                    room.swipes.clear()
                    room.matched_movies.clear()

                await broadcast_room(room, {"action": "loading", "message": "Подбираем фильмы и отзывы..."})
                movies = await ensure_movies_with_reviews(room, limit=15)
                room.deck = movies
                room.finished_users.clear()
                room.blitz_candidates.clear()
                room.blitz_votes.clear()
                room.status = "playing"
                for m in movies:
                    room.seen_movie_ids.add(m["kp_id"])

                await broadcast_room(room, {"action": "session_started", "movies": movies})
                await broadcast_lobby_rooms()

            elif action == "swipe":
                room = ROOMS.get(info.get("room") or "")
                if not room or room.status != "playing":
                    continue
                movie_id = int(data["movie_id"])
                liked = bool(data["liked"])
                uname = info["username"]

                await db.save_swipe(room.name, uname, movie_id, liked)
                room.swipes.setdefault(movie_id, {})[uname] = liked

                # Проверка 100% мэтча
                if liked and movie_id not in room.matched_movies:
                    votes = room.swipes[movie_id]
                    if all(votes.get(u, False) for u in room.users):
                        room.matched_movies.add(movie_id)
                        movie_obj = next((m for m in room.deck if m["kp_id"] == movie_id), None)
                        if movie_obj:
                            await db.save_match(room.name, movie_id, list(room.users.keys()))
                            await broadcast_room(room, {
                                "action": "match_found",
                                "movie": movie_obj,
                            })

            elif action == "deck_finished":
                room = ROOMS.get(info.get("room") or "")
                if not room or room.status != "playing":
                    continue
                room.finished_users.add(info["username"])

                if len(room.finished_users) >= len(room.users):
                    # Собираем Топ-3 по количеству лайков
                    scored = []
                    for m in room.deck:
                        mid = m["kp_id"]
                        likes = sum(1 for v in room.swipes.get(mid, {}).values() if v)
                        scored.append((likes, m["rating"], m))
                    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                    top_movies = []
                    for likes, _, m in scored[:3]:
                        item = dict(m)
                        item["likes_count"] = likes
                        item["total_users"] = len(room.users)
                        top_movies.append(item)

                    room.blitz_candidates = top_movies
                    await broadcast_room(room, {
                        "action": "no_match_results",
                        "top_movies": top_movies,
                        "is_host_name": room.host,
                    })

            elif action == "start_blitz":
                room = ROOMS.get(info.get("room") or "")
                if not room or room.host != info["username"] or not room.blitz_candidates:
                    continue
                room.status = "blitz"
                room.blitz_votes.clear()
                await broadcast_room(room, {
                    "action": "blitz_started",
                    "candidates": room.blitz_candidates,
                    "total_users": len(room.users),
                })

            elif action == "blitz_vote":
                room = ROOMS.get(info.get("room") or "")
                if not room or room.status != "blitz":
                    continue
                movie_id = int(data["movie_id"])
                room.blitz_votes[info["username"]] = movie_id

                await broadcast_room(room, {
                    "action": "blitz_progress",
                    "voted_count": len(room.blitz_votes),
                    "total_users": len(room.users),
                })

                if len(room.blitz_votes) >= len(room.users):
                    tally: dict[int, int] = {}
                    for mid in room.blitz_votes.values():
                        tally[mid] = tally.get(mid, 0) + 1
                    max_votes = max(tally.values())
                    leaders = [mid for mid, cnt in tally.items() if cnt == max_votes]
                    winner_id = random.choice(leaders)
                    winner_movie = next(
                        (m for m in room.blitz_candidates if m["kp_id"] == winner_id),
                        room.blitz_candidates[0],
                    )
                    await db.save_match(room.name, winner_id, list(room.users.keys()))
                    await broadcast_room(room, {
                        "action": "blitz_winner",
                        "movie": winner_movie,
                        "votes": max_votes,
                        "total_users": len(room.users),
                    })

            elif action == "return_to_room":
                room = ROOMS.get(info.get("room") or "")
                if not room or room.host != info["username"]:
                    continue
                room.status = "waiting"
                room.ready_users.clear()
                room.finished_users.clear()
                room.blitz_votes.clear()
                await broadcast_room(room, room.to_state_dict())
                await broadcast_lobby_rooms()

    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        await remove_user_from_room(ws)
        ONLINE_USERS.pop(ws, None)


async def main():
    await db.init_db()
    if await db.get_movies_count() == 0:
        await db.save_movies_bulk(FALLBACK_MOVIES)
    async with websockets.serve(
        handle_client,
        "0.0.0.0",
        8765,
        ping_interval=20,
        ping_timeout=20,
    ):
        print("[Сервер] CineSync-Online запущен на ws://0.0.0.0:8765")
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())