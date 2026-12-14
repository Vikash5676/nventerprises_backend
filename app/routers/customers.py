from typing import List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from app.database import db
from app.models.erp import new_id, now_iso
from app.utils.auth import get_current_user

router = APIRouter(prefix="/customers", tags=["Customers"])


class SettleUdhaarBody(BaseModel):
    amount: float
    mode: str = "cash"


@router.get("")
async def list_customers(user=Depends(get_current_user)):
    inv_pipeline = [
        {"$group": {
            "_id": {"$ifNull": ["$customer_phone", ""]},
            "name": {"$last": "$customer_name"},
            "invoice_count": {"$sum": 1},
            "total_billed": {"$sum": "$grand_total"},
            "total_udhaar": {"$sum": "$udhaar_amount"},
            "last_visit": {"$max": "$created_at"},
            "vehicles": {"$addToSet": "$vehicle_number"},
        }},
    ]
    invs = {d["_id"]: d async for d in db.invoices.aggregate(inv_pipeline)}

    jc_pipeline = [
        {"$group": {
            "_id": {"$ifNull": ["$phone", ""]},
            "name": {"$last": "$customer_name"},
            "last_visit": {"$max": "$created_at"},
            "vehicles": {"$addToSet": "$vehicle_number"},
        }},
    ]
    jcs = {d["_id"]: d async for d in db.jobcards.aggregate(jc_pipeline)}

    result: List[Dict[str, Any]] = []
    all_keys = set(invs.keys()) | set(jcs.keys())
    for key in all_keys:
        inv = invs.get(key, {})
        jc = jcs.get(key, {})
        vehicles = sorted({v for v in (inv.get("vehicles", []) + jc.get("vehicles", [])) if v})
        result.append({
            "phone": key,
            "name": inv.get("name") or jc.get("name") or "",
            "vehicle_numbers": vehicles,
            "invoice_count": inv.get("invoice_count", 0),
            "total_billed": round(float(inv.get("total_billed", 0)), 2),
            "total_udhaar": round(max(0.0, float(inv.get("total_udhaar", 0))), 2),
            "last_visit": inv.get("last_visit") or jc.get("last_visit") or "",
        })
    result.sort(key=lambda x: x["total_udhaar"], reverse=True)
    return result


@router.get("/{phone}/ledger")
async def customer_ledger(phone: str, user=Depends(get_current_user)):
    invs = await db.invoices.find({"customer_phone": phone}, {"_id": 0}).sort("created_at", -1).to_list(500)
    jcs = await db.jobcards.find({"phone": phone}, {"_id": 0}).sort("created_at", -1).to_list(500)
    payments = await db.udhaar_payments.find({"phone": phone}, {"_id": 0}).sort("created_at", -1).to_list(200)
    total_udhaar = round(max(0.0, sum(float(i.get("udhaar_amount", 0)) for i in invs)), 2)
    total_billed = round(sum(float(i.get("grand_total", 0)) for i in invs), 2)
    return {
        "phone": phone,
        "invoices": invs,
        "job_cards": jcs,
        "payments": payments,
        "total_billed": total_billed,
        "total_udhaar": total_udhaar,
    }


@router.post("/{phone}/settle")
async def settle_customer_udhaar(phone: str, body: SettleUdhaarBody, user=Depends(get_current_user)):
    clean_phone = phone.strip()
    if not clean_phone:
        raise HTTPException(400, detail="Phone number is required")
    remaining = round(float(body.amount), 2)
    if remaining <= 0:
        raise HTTPException(400, detail="Settlement amount must be greater than 0")

    pending_invoices = (
        await db.invoices.find({"customer_phone": clean_phone, "udhaar_amount": {"$gt": 0}})
        .sort("created_at", 1)
        .to_list(500)
    )
    total_pending = round(sum(float(i.get("udhaar_amount", 0)) for i in pending_invoices), 2)
    if total_pending <= 0:
        raise HTTPException(400, detail="No pending udhaar for this customer")
    if remaining > total_pending + 0.01:
        raise HTTPException(400, detail="Amount exceeds total pending udhaar")

    applied = 0.0
    for inv in pending_invoices:
        if remaining <= 0:
            break
        inv_udhaar = float(inv.get("udhaar_amount", 0))
        deduct = round(min(inv_udhaar, remaining), 2)
        new_udhaar = round(max(0.0, inv_udhaar - deduct), 2)
        inc_field = "upi_amount" if body.mode.lower() == "upi" else "cash_amount"
        await db.invoices.update_one(
            {"id": inv["id"]},
            {
                "$set": {"udhaar_amount": new_udhaar},
                "$inc": {inc_field: deduct},
            },
        )
        remaining = round(remaining - deduct, 2)
        applied = round(applied + deduct, 2)

    payment_record = {
        "id": new_id(),
        "phone": clean_phone,
        "amount": applied,
        "mode": body.mode.lower(),
        "created_at": now_iso(),
    }
    await db.udhaar_payments.insert_one(payment_record)
    return {
        "ok": True,
        "settled_amount": applied,
        "remaining_udhaar": round(max(0.0, total_pending - applied), 2),
    }
