
from typing import List
from fastapi import APIRouter, HTTPException, Depends
from app.database import db
from app.models.erp import InvoiceLine, JobCard, JobCardCreate, JobStatusUpdate, now_iso
from app.utils.auth import get_current_user
from pydantic import BaseModel
from collections import defaultdict

router = APIRouter(prefix="/jobcards", tags=["Job Cards"])

@router.get("")
async def list_jobcards(user=Depends(get_current_user)):
    docs = await db.jobcards.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return docs

@router.post("")
async def create_jobcard(body: JobCardCreate, user=Depends(get_current_user)):
    data = body.model_dump()
    if data.get("assigned_mechanic_id"):
        mech = await db.staff.find_one({"id": data["assigned_mechanic_id"]}, {"_id": 0})
        if mech:
            data["assigned_mechanic_name"] = mech["name"]
    jc = JobCard(**data)
    await db.jobcards.insert_one(jc.model_dump())
    return jc.model_dump()

@router.put("/{jc_id}/status")
async def update_jc_status(jc_id: str, body: JobStatusUpdate, user=Depends(get_current_user)):
    res = await db.jobcards.update_one(
        {"id": jc_id},
        {"$set": {"status": body.status, "updated_at": now_iso()}},
    )
    if res.matched_count == 0:
        raise HTTPException(404, detail="Job card not found")
    doc = await db.jobcards.find_one({"id": jc_id}, {"_id": 0})
    return doc

@router.delete("/{jc_id}")
async def delete_jobcard(jc_id: str, user=Depends(get_current_user)):
    await db.jobcards.delete_one({"id": jc_id})
    return {"ok": True}

class JobDraftLinesBody(BaseModel):
    lines: List[InvoiceLine]

def _part_qty_map(lines: list) -> dict:
    totals = defaultdict(float)
    for l in lines or []:
        d = l.model_dump() if hasattr(l, "model_dump") else dict(l)
        item_id = d.get("item_id")
        if item_id and d.get("item_type") == "part":
            qty = max(0.0, float(d.get("qty") or 0.0))
            totals[item_id] = round(totals[item_id] + qty, 3)
    return totals

@router.put("/{job_id}/draft-lines")
async def update_job_draft_lines(
    job_id: str,
    body: JobDraftLinesBody,
    user=Depends(get_current_user),
):
    jc = await db.jobcards.find_one({"id": job_id})
    if not jc:
        raise HTTPException(404, detail="Job card not found")
    if jc.get("status") == "invoiced":
        raise HTTPException(400, detail="Cannot edit lines on an invoiced job card")

    old_map = _part_qty_map(jc.get("draft_lines", []))
    new_map = _part_qty_map(body.lines)
    all_ids = set(old_map.keys()) | set(new_map.keys())

    # Validate available stock before increasing reservations
    for item_id in all_ids:
        diff = round(new_map.get(item_id, 0.0) - old_map.get(item_id, 0.0), 3)
        if diff > 0:
            part = await db.inventory.find_one({"id": item_id})
            if part:
                physical = float(part.get("stock") or 0.0)
                reserved = float(part.get("reserved_qty") or 0.0)
                available = round(physical - reserved, 3)
                if diff > available:
                    raise HTTPException(
                        400,
                        detail=f"Only {available} units available for {part.get('name', 'part')} ({reserved} already on job cards)",
                    )

    for item_id in all_ids:
        diff = round(new_map.get(item_id, 0.0) - old_map.get(item_id, 0.0), 3)
        if diff != 0:
            await db.inventory.update_one(
                {"id": item_id},
                {"$inc": {"reserved_qty": diff}},
            )

    clean_lines = [l.model_dump() for l in body.lines]
    await db.jobcards.update_one(
        {"id": job_id},
        {"$set": {"draft_lines": clean_lines, "updated_at": now_iso()}},
    )
    return {"ok": True, "count": len(clean_lines)}