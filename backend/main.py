import os
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, File, UploadFile, Query, HTTPException, Depends, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import create_engine, Column, Integer, String, Float, ForeignKey, Text, Boolean, inspect, text, func
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session, relationship
import numpy as np
import tensorflow as tf
from tensorflow import keras
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, EmailStr, Field

from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_requests

from authlib.integrations.starlette_client import OAuth
from dotenv import load_dotenv
from starlette.middleware.sessions import SessionMiddleware

# --- 1. Configuration & Security ---
load_dotenv()

SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY environment variable is required.")
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "360152998799-iud4ufqjuqb5ak9jjl44dl4pm8iki0je.apps.googleusercontent.com")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/login")

# --- 2. OAuth & AI Model Loading ---
oauth = OAuth()
oauth.register(
    name='google',
    client_id=GOOGLE_CLIENT_ID,
    client_secret=GOOGLE_CLIENT_SECRET,
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile'}
)

os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
MODEL_PATH = Path(__file__).resolve().parent / "model_exp03b_saved"

try:
    model = keras.Sequential([
        keras.layers.TFSMLayer(str(MODEL_PATH), call_endpoint='serving_default')
    ])
except Exception as e:
    print(f"Model Load Failed: {e}")
    model = None

# --- 3. Database Configuration ---
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./oraq_app.db")
engine_options = {"pool_pre_ping": True}
if DATABASE_URL.startswith("sqlite"):
    engine_options["connect_args"] = {"check_same_thread": False}
engine = create_engine(DATABASE_URL, **engine_options)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=True)  # Nullable for Google users
    full_name = Column(String)
    age = Column(Integer, nullable=True)
    gender = Column(String, nullable=True)
    blood_type = Column(String, nullable=True)
    smoker = Column(Boolean, nullable=True, default=False)
    alcohol = Column(Boolean, nullable=True, default=False)
    scans = relationship("Scan", back_populates="owner")

class Scan(Base):
    __tablename__ = "scans"
    id = Column(Integer, primary_key=True, index=True)
    date = Column(String, nullable=False)
    prob_percent = Column(Float, nullable=False)
    level = Column(String, nullable=False)
    summary = Column(String)
    details = Column(Text) # JSON string
    recommendations = Column(Text) # JSON string
    owner_id = Column(Integer, ForeignKey("users.id"))
    owner = relationship("User", back_populates="scans")

Base.metadata.create_all(bind=engine)


def migrate_sqlite_user_columns():
    if "sqlite" not in DATABASE_URL:
        return
    try:
        inspector = inspect(engine)
        cols = {c["name"] for c in inspector.get_columns("users")}
        with engine.begin() as conn:
            if "smoker" not in cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN smoker BOOLEAN DEFAULT 0"))
            if "alcohol" not in cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN alcohol BOOLEAN DEFAULT 0"))
    except Exception as e:
        print(f"User table migration: {e}")


migrate_sqlite_user_columns()

# --- 4. Utilities & Dependencies ---
def get_db():
    db = SessionLocal()
    try: yield db
    finally: db.close()

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

async def extract_login_credentials(request: Request):
    content_type = request.headers.get("content-type", "").lower()
    email = None
    password = None

    if "application/json" in content_type:
        try:
            payload = await request.json()
        except json.JSONDecodeError:
            payload = {}

        if isinstance(payload, dict):
            email = payload.get("email") or payload.get("username")
            password = payload.get("password")
    else:
        form = await request.form()
        email = form.get("username") or form.get("email")
        password = form.get("password")

    if not isinstance(email, str) or not isinstance(password, str) or not email.strip() or not password:
        raise HTTPException(status_code=400, detail="Email and password are required.")

    return email.strip().lower(), password

async def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=401,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        email = payload.get("sub")
        if not isinstance(email, str) or not email: raise credentials_exception
    except JWTError: raise credentials_exception
    user = db.query(User).filter(func.lower(User.email) == email.lower()).first()
    if user is None: raise credentials_exception
    return user

# --- 5. AI Image Preprocessing ---
MEAN, STD = np.array([0.485, 0.456, 0.406]), np.array([0.229, 0.224, 0.225])

ALLOWED_IMAGE_CONTENT_TYPES = {"image/jpeg", "image/jpg", "image/png"}
ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG"}
MAX_IMAGE_SIZE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000


def validate_image_upload(image_bytes: bytes, content_type: Optional[str]) -> None:
    """Validate an uploaded scan before passing it to the AI model."""
    if not image_bytes:
        raise HTTPException(status_code=400, detail="Uploaded image is empty.")

    if len(image_bytes) > MAX_IMAGE_SIZE_BYTES:
        raise HTTPException(status_code=413, detail="Image must be 10 MB or smaller.")

    normalized_content_type = (content_type or "").split(";", 1)[0].strip().lower()
    if (
        normalized_content_type
        and normalized_content_type != "application/octet-stream"
        and normalized_content_type not in ALLOWED_IMAGE_CONTENT_TYPES
    ):
        raise HTTPException(
            status_code=415,
            detail="Only JPEG and PNG images are supported.",
        )

    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            image_format = (img.format or "").upper()
            width, height = img.size

            if image_format not in ALLOWED_IMAGE_FORMATS:
                raise HTTPException(
                    status_code=415,
                    detail="Only JPEG and PNG images are supported.",
                )

            if width <= 0 or height <= 0:
                raise HTTPException(status_code=400, detail="Image dimensions are invalid.")

            if width * height > MAX_IMAGE_PIXELS:
                raise HTTPException(status_code=413, detail="Image dimensions are too large.")

            img.verify()
    except HTTPException:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        raise HTTPException(status_code=400, detail="Uploaded file is not a valid image.")


def preprocess_image(image_bytes):
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB").resize((224, 224))
    x = np.array(img).astype(np.float32) / 255.0
    x = (x - MEAN) / STD
    return np.expand_dims(x, axis=0)

# --- 6. Pydantic Schemas ---
class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=72)
    full_name: str = Field(min_length=1, max_length=100)

class Token(BaseModel):
    access_token: str
    token_type: str


class UserProfileOut(BaseModel):
    full_name: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    blood_type: Optional[str] = None
    smoker: bool = False
    alcohol: bool = False


class LoginTokenResponse(BaseModel):
    access_token: str
    token_type: str
    email: str
    profile: UserProfileOut


def user_to_profile_out(user: User) -> UserProfileOut:
    return UserProfileOut(
        full_name=user.full_name,
        age=user.age,
        gender=user.gender,
        blood_type=user.blood_type,
        smoker=bool(user.smoker) if user.smoker is not None else False,
        alcohol=bool(user.alcohol) if user.alcohol is not None else False,
    )


class UserUpdate(BaseModel):
    full_name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    age: Optional[int] = Field(default=None, ge=0, le=120)
    gender: Optional[str] = Field(default=None, max_length=50)
    blood_type: Optional[str] = Field(default=None, max_length=10)
    smoker: Optional[bool] = None
    alcohol: Optional[bool] = None

class GoogleMobileLoginRequest(BaseModel):
    id_token: str
    email: EmailStr
    display_name: Optional[str] = None

# --- 7. API Setup ---
app = FastAPI(title="OraQ Oral Health AI API")
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# --- 8. API Endpoints ---

# [AUTH] Signup
@app.post("/auth/signup")
async def signup(user_in: UserCreate, db: Session = Depends(get_db)):
    email = user_in.email.lower()
    full_name = user_in.full_name.strip()
    if not full_name:
        raise HTTPException(status_code=422, detail="Full name cannot be blank.")
    if len(user_in.password.encode("utf-8")) > 72:
        raise HTTPException(status_code=422, detail="Password is too long.")
    if db.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(status_code=400, detail="Email already registered.")
    new_user = User(
        email=email,
        hashed_password=pwd_context.hash(user_in.password),
        full_name=full_name
    )
    db.add(new_user)
    db.commit()
    return {"message": "Signup successful"}

# [AUTH] Login
@app.post("/auth/login", response_model=LoginTokenResponse)
async def login(request: Request, db: Session = Depends(get_db)):
    email, password = await extract_login_credentials(request)
    user = db.query(User).filter(func.lower(User.email) == email.lower()).first()
    if not user or not user.hashed_password or not pwd_context.verify(password, user.hashed_password):
        raise HTTPException(
            status_code=401,
            detail="Incorrect email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    db.refresh(user)
    access_token = create_access_token(data={"sub": user.email})
    return LoginTokenResponse(
        access_token=access_token,
        token_type="bearer",
        email=user.email,
        profile=user_to_profile_out(user),
    )

# [GOOGLE AUTH] Google Login
@app.get("/auth/google/login")
async def google_login(request: Request):
    redirect_uri = request.url_for('google_auth') 
    return await oauth.google.authorize_redirect(request, redirect_uri)

# [GOOGLE AUTH] Google Callback
@app.get("/auth/google/callback", name="google_auth")
async def google_auth(request: Request, db: Session = Depends(get_db)):
    try:
        token = await oauth.google.authorize_access_token(request)
    except Exception:
        raise HTTPException(status_code=400, detail="Google authentication failed")
    
    user_info = token.get('userinfo') or {}
    email = user_info.get('email')
    if not email or not user_info.get('email_verified', False):
        raise HTTPException(status_code=400, detail="Google email is missing or not verified")
    email = email.lower()

    user = db.query(User).filter(func.lower(User.email) == email).first()
    if not user:
        user = User(
            email=email,
            full_name=user_info.get('name'),
            hashed_password=None
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    
    access_token = create_access_token(data={"sub": user.email})
    return {"access_token": access_token, "token_type": "bearer", "method": "google"}

@app.post("/auth/google/mobile", response_model=LoginTokenResponse)
async def google_mobile_login(payload: GoogleMobileLoginRequest, db: Session = Depends(get_db)):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=500, detail="Google login is not configured.")

    try:
        idinfo = google_id_token.verify_oauth2_token(
            payload.id_token,
            google_requests.Request(),
            audience=GOOGLE_CLIENT_ID,
        )
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid Google ID token")

    token_email = idinfo.get("email")
    if not token_email or token_email.lower() != payload.email.lower():
        raise HTTPException(status_code=400, detail="Email mismatch between token and request")

    if not idinfo.get("email_verified", False):
        raise HTTPException(status_code=400, detail="Google email not verified")
    token_email = token_email.lower()

    user = db.query(User).filter(func.lower(User.email) == token_email).first()
    if not user:
        user = User(
            email=token_email,
            full_name=payload.display_name or idinfo.get("name"),
            hashed_password=None
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    db.refresh(user)
    access_token = create_access_token(data={"sub": user.email})
    return LoginTokenResponse(
        access_token=access_token,
        token_type="bearer",
        email=user.email,
        profile=user_to_profile_out(user),
    )

# 1. AI Diagnosis (predictRisk)
@app.post("/scans/predict")
async def predict_risk(image: UploadFile = File(...), current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if model is None:
        raise HTTPException(status_code=500, detail="AI Model not loaded on server.")
    
    contents = await image.read(MAX_IMAGE_SIZE_BYTES + 1)
    validate_image_upload(contents, image.content_type)
    x = preprocess_image(contents)
    predictions = model.predict(x, verbose=0)

    output = next(iter(predictions.values()), None) if isinstance(predictions, dict) else predictions
    values = np.asarray(output).reshape(-1) if output is not None else np.array([])
    if values.size == 0:
        raise HTTPException(status_code=500, detail="AI model returned no prediction.")
    p = float(values[0])

    if not np.isfinite(p) or not 0.0 <= p <= 1.0:
        raise HTTPException(status_code=500, detail="AI model returned an invalid prediction.")

    prob_percent = round(p * 100, 2)
    level = "Risk" if p >= 0.7 else ("Caution" if p >= 0.3 else "Normal")
    summary = f"{level} Detected"
    
    details_data = {"teeth": "Needs Check" if p > 0.5 else "Normal", "gums": "Healthy", "plaque": "Moderate"}
    recs_data = ["Brush thoroughly", "Visit dentist if pain persists"]

    new_scan = Scan(
        owner_id=current_user.id,
        # Store an unambiguous UTC timestamp. The frontend converts this to
        # the user's device timezone when displaying scan history.
        date=datetime.now(timezone.utc).isoformat(),
        prob_percent=prob_percent,
        level=level,
        summary=summary,
        details=json.dumps(details_data),
        recommendations=json.dumps(recs_data)
    )
    db.add(new_scan)
    db.commit()
    
    return {"prob_percent": prob_percent, "level": level, "summary": summary, "details": details_data, "recommendations": recs_data}

# 2. History Lookup (getHistory)
@app.get("/scans/history")
async def get_history(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(Scan).filter(Scan.owner_id == current_user.id).order_by(Scan.id.desc()).all()
    recent_scans = [{"scan_id": r.id, "date": r.date, "prob_percent": r.prob_percent, "level": r.level, "summary": r.summary} for r in rows]
    return {"total_scans": len(rows), "recent_scans": recent_scans}

# 3. Detail View (getScanDetail)
@app.get("/scans/detail/{scan_id}")
async def get_scan_detail(scan_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    scan = db.query(Scan).filter(Scan.id == scan_id, Scan.owner_id == current_user.id).first()
    if not scan:
        raise HTTPException(status_code=404, detail="Scan not found")
    return {"probability": scan.prob_percent, "status_labels": scan.level, "details": json.loads(scan.details), "advice_list": json.loads(scan.recommendations)}

# 4. Delete Record (deleteScan)
@app.delete("/scans/delete/{scan_id}")
async def delete_scan(scan_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    scan = db.query(Scan).filter(Scan.id == scan_id, Scan.owner_id == current_user.id).first()
    if not scan:
        raise HTTPException(status_code=404, detail="Scan not found")
    db.delete(scan)
    db.commit()
    return {"success_status": True, "message": "Record deleted successfully"}

# [USER] Profile Management
@app.get("/users/me")
async def read_profile(current_user: User = Depends(get_current_user)):
    return {
        "full_name": current_user.full_name,
        "age": current_user.age,
        "gender": current_user.gender,
        "blood_type": current_user.blood_type,
        "smoker": bool(current_user.smoker) if current_user.smoker is not None else False,
        "alcohol": bool(current_user.alcohol) if current_user.alcohol is not None else False,
    }


@app.patch("/users/me")
async def update_profile(user_update: UserUpdate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    raw = (
        user_update.model_dump(exclude_unset=True)
        if hasattr(user_update, "model_dump")
        else user_update.dict(exclude_unset=True)
    )
    if isinstance(raw.get("full_name"), str):
        raw["full_name"] = raw["full_name"].strip()
        if not raw["full_name"]:
            raise HTTPException(status_code=422, detail="Full name cannot be blank.")
    for key, value in raw.items():
        setattr(current_user, key, value)
    db.add(current_user)
    db.commit()
    db.refresh(current_user)
    return {"message": "Profile updated"}
