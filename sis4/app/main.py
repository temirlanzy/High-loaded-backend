"""TaskFlow SIS #4: scalable and resilient To-Do API."""
import asyncio
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Literal, Optional

import jwt
import redis
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_fastapi_instrumentator import Instrumentator
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (DateTime, ForeignKey, Index, String, Text, UniqueConstraint,
                        create_engine, func, select, text)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("taskflow")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://taskflow:taskflow@postgres:5432/taskflow")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
JWT_SECRET = os.getenv("JWT_SECRET", "development-only-change-me")
JWT_TTL_MIN = int(os.getenv("JWT_TTL_MIN", "60"))
CACHE_TTL = int(os.getenv("CACHE_TTL", "60"))
KAFKA_BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")

engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=10, max_overflow=20)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
redis_client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=0.3, socket_timeout=0.3)

# A small fail-open circuit breaker for cache access. API reads fall back to PostgreSQL.
_cache_failures = 0
_cache_open_until = 0.0

def cache_get(key: str):
    global _cache_failures, _cache_open_until
    if time.monotonic() < _cache_open_until:
        return None
    try:
        value = redis_client.get(key)
        _cache_failures = 0
        return value
    except redis.RedisError as exc:
        _cache_failures += 1
        if _cache_failures >= 3:
            _cache_open_until = time.monotonic() + 10
        log.warning("Redis read failed; falling back to PostgreSQL: %s", exc)
        return None

def cache_set(key: str, value: str):
    global _cache_failures, _cache_open_until
    if time.monotonic() < _cache_open_until:
        return
    try:
        redis_client.setex(key, CACHE_TTL, value)
        _cache_failures = 0
    except redis.RedisError as exc:
        _cache_failures += 1
        if _cache_failures >= 3:
            _cache_open_until = time.monotonic() + 10
        log.warning("Redis write failed; continuing without cache: %s", exc)

def cache_delete(key: str):
    try:
        redis_client.delete(key)
    except redis.RedisError as exc:
        log.warning("Redis invalidation failed: %s", exc)

def invalidate_user_cache(user_id: int):
    try:
        keys = list(redis_client.scan_iter(match=f"tasks:user:{user_id}:*"))
        if keys:
            redis_client.delete(*keys)
    except redis.RedisError as exc:
        log.warning("Redis cache invalidation failed: %s", exc)

def utcnow():
    return dt.datetime.now(dt.timezone.utc)

class Base(DeclarativeBase): pass

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[Optional[str]] = mapped_column(Text, default=None)
    status: Mapped[str] = mapped_column(String(20), default="todo")
    priority: Mapped[str] = mapped_column(String(20), default="medium")
    due_date: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    __table_args__ = (Index("ix_tasks_user_status_created", "user_id", "status", "created_at"),)

class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    topic: Mapped[str] = mapped_column(String(200), index=True)
    event_key: Mapped[str] = mapped_column(String(100))
    payload: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    published_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    attempts: Mapped[int] = mapped_column(default=0)

Status = Literal["todo", "in_progress", "done"]
Priority = Literal["low", "medium", "high"]
class Credentials(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=255)
    password: str = Field(min_length=8, max_length=128)
class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: Optional[str] = None
    status: Status = "todo"
    priority: Priority = "medium"
    due_date: Optional[dt.datetime] = None
class TaskUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = None
    status: Optional[Status] = None
    priority: Optional[Priority] = None
    due_date: Optional[dt.datetime] = None
class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str
    description: Optional[str]
    status: str
    priority: str
    due_date: Optional[dt.datetime]
    created_at: dt.datetime
    updated_at: dt.datetime
class TaskList(BaseModel):
    items: list[TaskOut]
    total: int
    limit: int
    offset: int

bearer = HTTPBearer(auto_error=False)
def get_db():
    with SessionLocal() as db:
        yield db

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"{salt.hex()}${digest.hex()}"
def verify_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split("$")
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 200_000)
    return hmac.compare_digest(digest.hex(), digest_hex)
def create_token(user_id: int) -> str:
    return jwt.encode({"sub": str(user_id), "exp": utcnow() + dt.timedelta(minutes=JWT_TTL_MIN)}, JWT_SECRET, algorithm="HS256")
def current_user(creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer), db: Session = Depends(get_db)) -> User:
    if creds is None: raise HTTPException(401, "Not authenticated")
    try: user_id = int(jwt.decode(creds.credentials, JWT_SECRET, algorithms=["HS256"])["sub"])
    except (jwt.PyJWTError, KeyError, ValueError): raise HTTPException(401, "Invalid or expired token")
    user = db.get(User, user_id)
    if user is None: raise HTTPException(401, "User not found")
    return user

def add_event(db: Session, event_type: str, task: Task):
    payload = {"event": event_type, "task_id": task.id, "user_id": task.user_id,
               "title": task.title, "status": task.status, "priority": task.priority,
               "occurred_at": utcnow().isoformat()}
    db.add(OutboxEvent(topic="task-events", event_key=str(task.id), payload=json.dumps(payload)))

def serialize_task(task: Task):
    return TaskOut.model_validate(task).model_dump(mode="json")

async def outbox_publisher(stop: asyncio.Event):
    """At-least-once publisher: DB outbox survives Kafka outages; consumers should be idempotent."""
    from aiokafka import AIOKafkaProducer
    producer = None
    while not stop.is_set():
        try:
            if producer is None:
                producer = AIOKafkaProducer(bootstrap_servers=KAFKA_BOOTSTRAP,
                    value_serializer=lambda v: json.dumps(v).encode(), enable_idempotence=True)
                await producer.start()
            with SessionLocal() as db:
                events = db.scalars(select(OutboxEvent).where(OutboxEvent.published_at.is_(None))
                    .order_by(OutboxEvent.id).limit(50).with_for_update(skip_locked=True)).all()
                for event in events:
                    event.attempts += 1
                    await producer.send_and_wait(event.topic, json.loads(event.payload), key=event.event_key.encode())
                    event.published_at = utcnow()
                db.commit()
            await asyncio.sleep(0.5 if events else 1.5)
        except asyncio.CancelledError:
            break
        except Exception:
            log.exception("Kafka publisher unavailable; outbox will retry")
            if producer:
                try: await producer.stop()
                except Exception: pass
                producer = None
            await asyncio.sleep(3)
    if producer:
        await producer.stop()

@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(engine)
    stop = asyncio.Event()
    publisher_task = asyncio.create_task(outbox_publisher(stop))
    app.state.publisher_task = publisher_task
    yield
    stop.set()
    publisher_task.cancel()
    try: await publisher_task
    except asyncio.CancelledError: pass

app = FastAPI(title="TaskFlow SIS #4 — Scale-out & Resilience", version="4.0.0", lifespan=lifespan)
Instrumentator().instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)
@app.exception_handler(RequestValidationError)
async def validation_handler(request, exc):
    errors = [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"]} for e in exc.errors()]
    return JSONResponse(status_code=400, content={"detail": "Invalid input", "errors": errors})

@app.get("/health/live")
def live(): return {"status": "alive"}
@app.get("/health/ready")
def ready(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ready"}
@app.get("/metrics-info")
def metrics_info(): return {"service": "taskflow-api", "version": "4.0.0"}

@app.post("/v1/auth/register", status_code=201)
def register(body: Credentials, db: Session = Depends(get_db)):
    email = body.email.lower()
    if db.scalar(select(User).where(User.email == email)): raise HTTPException(409, "Email already registered")
    user = User(email=email, password_hash=hash_password(body.password)); db.add(user)
    try: db.commit()
    except IntegrityError:
        db.rollback(); raise HTTPException(409, "Email already registered")
    return {"id": user.id, "email": user.email}
@app.post("/v1/auth/login")
def login(body: Credentials, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    if user is None or not verify_password(body.password, user.password_hash): raise HTTPException(401, "Invalid email or password")
    return {"access_token": create_token(user.id), "token_type": "bearer"}

@app.post("/v1/tasks", status_code=201, response_model=TaskOut)
def create_task(body: TaskCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    task = Task(user_id=user.id, **body.model_dump()); db.add(task); db.flush(); add_event(db, "task.created", task); db.commit(); db.refresh(task)
    invalidate_user_cache(user.id)
    return task
@app.get("/v1/tasks", response_model=TaskList)
def list_tasks(status: Optional[Status] = None, priority: Optional[Priority] = None,
               limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
               user: User = Depends(current_user), db: Session = Depends(get_db)):
    cache_key = f"tasks:user:{user.id}:{status or 'all'}:{priority or 'all'}:{limit}:{offset}"
    cached = cache_get(cache_key)
    if cached:
        try: return TaskList.model_validate_json(cached)
        except Exception: cache_delete(cache_key)
    conds = [Task.user_id == user.id]
    if status: conds.append(Task.status == status)
    if priority: conds.append(Task.priority == priority)
    total = db.scalar(select(func.count()).select_from(Task).where(*conds)) or 0
    items = db.scalars(select(Task).where(*conds).order_by(Task.id.desc()).limit(limit).offset(offset)).all()
    result = TaskList(items=items, total=total, limit=limit, offset=offset)
    cache_set(cache_key, result.model_dump_json())
    return result
@app.get("/v1/tasks/{task_id}", response_model=TaskOut)
def get_task(task_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    task = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
    if task is None: raise HTTPException(404, "Task not found")
    return task
@app.patch("/v1/tasks/{task_id}", response_model=TaskOut)
def update_task(task_id: int, body: TaskUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    task = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
    if task is None: raise HTTPException(404, "Task not found")
    changes = body.model_dump(exclude_unset=True)
    if "title" in changes and changes["title"] is None: raise HTTPException(400, "title cannot be null")
    for field, value in changes.items(): setattr(task, field, value)
    task.updated_at = utcnow(); db.flush(); add_event(db, "task.updated", task); db.commit(); db.refresh(task)
    invalidate_user_cache(user.id)
    return task
@app.delete("/v1/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    task = db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
    if task is None: raise HTTPException(404, "Task not found")
    add_event(db, "task.deleted", task); db.delete(task); db.commit()
    invalidate_user_cache(user.id)
    return Response(status_code=204)
