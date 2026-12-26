import re
from typing import Optional, Dict, Any, List
from fastapi import APIRouter, HTTPException, Depends
from app.database import db
from app.models.erp import InventoryItem, InventoryUpsert, BulkImportBody, new_id, now_iso
from app.utils.auth import get_current_user

router = APIRouter(prefix="/inventory", tags=["Inventory"])


def _normalize_models(models: Optional[List[str]]) -> List[str]:
    if not models:
        return []
    seen = set()
    cleaned: List[str] = []
    for m in models:
        val = str(m).strip()
        if val and val.lower() not in seen:
            seen.add(val.lower())
            cleaned.append(val)
    return cleaned


async def _log_movement(
    item_id: str,
    item_name: str,
    delta: float,
    reason: str,
    reference_id: Optional[str] = None,
) -> None:
    if delta == 0:
        return
    await db.stock_movements.insert_one({
        "id": new_id(),
        "item_id": item_id,
        "item_name": item_name,
        "delta": float(delta),
        "reason": reason,
        "reference_id": reference_id,
        "created_at": now_iso(),
    })


@router.get("")
async def list_inventory(q: Optional[str] = None, user=Depends(get_current_user)):
    query: Dict[str, Any] = {}
    if q and q.strip():
        clean_q = q.strip()
        escaped = re.escape(clean_q)
        query = {
            "$or": [
                {"name": {"$regex": escaped, "$options": "i"}},
                {"barcode": clean_q},
                {"hsn_sac": {"$regex": escaped, "$options": "i"}},
                {"compatible_models": {"$regex": escaped, "$options": "i"}},
            ]
        }
    docs = await db.inventory.find(query, {"_id": 0}).sort("name", 1).to_list(2000)
    return docs


@router.post("/bulk_import")
async def inventory_bulk_import(body: BulkImportBody, user=Depends(get_current_user)):
    created, updated = 0, 0
    for r in body.rows:
        name = r.name.strip()
        if not name:
            continue
        barcode = r.barcode.strip() if r.barcode and r.barcode.strip() else None
        stock_val = max(0.0, float(r.stock)) if r.item_type == "part" else 0.0
        price_val = max(0.0, float(r.unit_price))
        threshold_val = max(0.0, float(r.low_stock_threshold))

        patch_data = {
            "name": name,
            "item_type": r.item_type,
            "hsn_sac": r.hsn_sac.strip(),
            "compatible_models": _normalize_models(r.compatible_models),
            "stock": stock_val,
            "unit_price": price_val,
            "low_stock_threshold": threshold_val,
            "rack_location": r.rack_location.strip(),
            "gst_rate": float(r.gst_rate),
            "barcode": barcode,
        }

        existing = None
        if body.upsert_by_barcode and barcode:
            existing = await db.inventory.find_one({"barcode": barcode})
        if not existing:
            existing = await db.inventory.find_one({"name": name})

        if existing:
            prev_stock = float(existing.get("stock", 0.0))
            await db.inventory.update_one({"id": existing["id"]}, {"$set": patch_data})
            if existing.get("item_type") == "part" or r.item_type == "part":
                await _log_movement(
                    existing["id"],
                    name,
                    stock_val - prev_stock,
                    "csv_import",
                    existing["id"],
                )
            updated += 1
        else:
            item = InventoryItem(**patch_data)
            await db.inventory.insert_one(item.model_dump())
            if item.item_type == "part" and item.stock > 0:
                await _log_movement(item.id, item.name, item.stock, "csv_import", item.id)
            created += 1
    return {"created": created, "updated": updated}


@router.post("")
async def create_inventory(body: InventoryUpsert, user=Depends(get_current_user)):
    data = body.model_dump()
    data["name"] = data["name"].strip()
    if not data["name"]:
        raise HTTPException(400, detail="Item name is required")
    data["compatible_models"] = _normalize_models(data.get("compatible_models"))
    data["barcode"] = data["barcode"].strip() if data.get("barcode") and data["barcode"].strip() else None
    data["hsn_sac"] = (data.get("hsn_sac") or "").strip()
    data["rack_location"] = (data.get("rack_location") or "").strip()
    data["stock"] = max(0.0, float(data.get("stock", 0.0))) if data["item_type"] == "part" else 0.0
    data["reserved_qty"] = max(0.0, float(data.get("reserved_qty", 0.0))) if data["item_type"] == "part" else 0.0
    data["unit_price"] = max(0.0, float(data.get("unit_price", 0.0)))
    data["low_stock_threshold"] = max(0.0, float(data.get("low_stock_threshold", 5.0)))

    item = InventoryItem(**data)
    doc = item.model_dump()
    await db.inventory.insert_one(doc)
    if item.item_type == "part" and item.stock > 0:
        await _log_movement(item.id, item.name, item.stock, "initial_stock", item.id)
    doc.pop("_id", None)
    return doc


@router.put("/{item_id}")
async def update_inventory(item_id: str, body: InventoryUpsert, user=Depends(get_current_user)):
    current = await db.inventory.find_one({"id": item_id})
    if not current:
        raise HTTPException(404, detail="Item not found")

    data = body.model_dump()
    data["name"] = data["name"].strip()
    if not data["name"]:
        raise HTTPException(400, detail="Item name is required")
    data["compatible_models"] = _normalize_models(data.get("compatible_models"))
    data["barcode"] = data["barcode"].strip() if data.get("barcode") and data["barcode"].strip() else None
    data["stock"] = max(0.0, float(data.get("stock", 0.0))) if data["item_type"] == "part" else 0.0
    data["unit_price"] = max(0.0, float(data.get("unit_price", 0.0)))
    data["low_stock_threshold"] = max(0.0, float(data.get("low_stock_threshold", 5.0)))

    await db.inventory.update_one({"id": item_id}, {"$set": data})
    prev_stock = float(current.get("stock", 0.0))
    if data["item_type"] == "part":
        await _log_movement(item_id, data["name"], data["stock"] - prev_stock, "manual_edit", item_id)

    doc = await db.inventory.find_one({"id": item_id}, {"_id": 0})
    return doc


@router.delete("/{item_id}")
async def delete_inventory(item_id: str, user=Depends(get_current_user)):
    res = await db.inventory.delete_one({"id": item_id})
    if res.deleted_count == 0:
        raise HTTPException(404, detail="Item not found")
    return {"ok": True}