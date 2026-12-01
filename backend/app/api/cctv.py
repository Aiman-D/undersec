import cv2
import numpy as np
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool

from app.ml.cctv_engine import SHOWROOM_ZONES, analyze_cctv_frame, analyze_frame, get_annotated_jpeg_frame

router = APIRouter()


@router.get("/feed")
async def get_cctv_feed():
    """YOLOv8 detections and zone-intrusion analysis for the latest frame from CCTV_SOURCE."""
    return await run_in_threadpool(analyze_cctv_frame, None)


@router.get("/frame")
async def get_cctv_frame():
    """The latest frame with zones and detections drawn on it, as JPEG."""
    jpeg_bytes = await run_in_threadpool(get_annotated_jpeg_frame)
    return Response(content=jpeg_bytes, media_type="image/jpeg", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@router.get("/zones")
async def get_zones():
    return {"zones": SHOWROOM_ZONES}


@router.post("/analyze")
async def analyze_upload(request: Request):
    """Run the zone engine on an uploaded still image (raw JPEG/PNG request body)."""
    body = await request.body()
    frame = cv2.imdecode(np.frombuffer(body, dtype=np.uint8), cv2.IMREAD_COLOR) if body else None
    if frame is None:
        raise HTTPException(status_code=400, detail="Send a JPEG or PNG image as the request body.")
    return await run_in_threadpool(analyze_frame, frame, None, {})
