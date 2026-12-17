from typing import Optional
from fastapi import APIRouter, HTTPException, Depends
from app.database import db
from app.models.erp import Invoice, InvoiceCreate, InvoiceLine, new_id, now_iso
from app.utils.auth import get_current_user
from collections import defaultdict
from pydantic import BaseModel

router = APIRouter(prefix="/invoices", tags=["Invoices"])


async def _next_invoice_no() -> str:
    count = await db.invoices.count_documents({})
    return f"INV-{count + 1:05d}"

def _part_qty_map(lines: list) -> dict:
    totals = defaultdict(float)
    for l in lines or []:
        d = l.model_dump() if hasattr(l, "model_dump") else dict(l)
        item_id = d.get("item_id")
        if item_id and d.get("item_type") == "part":
            qty = max(0.0, float(d.get("qty") or 0.0))
            totals[item_id] = round(totals[item_id] + qty, 3)
    return totals

@router.get("")
async def list_invoices(q: Optional[str] = None, user=Depends(get_current_user)):
    query = {}
    if q and q.strip():
        s = q.strip()
        query = {
            "$or": [
                {"invoice_no": {"$regex": s, "$options": "i"}},
                {"customer_name": {"$regex": s, "$options": "i"}},
                {"customer_phone": {"$regex": s, "$options": "i"}},
                {"vehicle_number": {"$regex": s, "$options": "i"}},
            ]
        }
    return await db.invoices.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)


@router.post("")
async def create_invoice(body: InvoiceCreate, user=Depends(get_current_user)):
    if not body.lines:
        raise HTTPException(400, detail="At least one invoice line is required")

    shop = await db.shop.find_one({}, {"_id": 0}) or {}
    shop_state = (shop.get("state") or "Jharkhand").strip().lower()
    cust_state = (body.customer_state or shop_state).strip().lower()
    interstate = bool(cust_state and shop_state and cust_state != shop_state)

    # 1. Calculate per-line net amounts after line-level discounts
    pre_bill_lines = []
    gross_subtotal = 0.0
    net_after_line_disc = 0.0

    for raw in body.lines:
        name = (raw.name or "").strip()
        if not name:
            raise HTTPException(400, detail="Line item name is required")
        qty = max(0.0, float(raw.qty))
        unit_price = max(0.0, float(raw.unit_price))
        line_gross = round(qty * unit_price, 2)

        d_type = (raw.discount_type or "").strip().lower()
        d_val = max(0.0, float(raw.discount_value or 0.0))
        if d_type == "pct":
            line_disc = round(line_gross * min(100.0, d_val) / 100.0, 2)
        elif d_type == "flat":
            line_disc = round(min(line_gross, d_val), 2)
        else:
            d_type = ""
            d_val = 0.0
            line_disc = 0.0

        line_after_disc = round(max(0.0, line_gross - line_disc), 2)
        gross_subtotal = round(gross_subtotal + line_gross, 2)
        net_after_line_disc = round(net_after_line_disc + line_after_disc, 2)

        pre_bill_lines.append({
            "raw": raw,
            "name": name,
            "qty": qty,
            "unit_price": unit_price,
            "discount_type": d_type,
            "discount_value": d_val,
            "line_after_disc": line_after_disc,
        })

    # 2. Calculate overall bill-level discount on top of line-discounted subtotal
    bill_d_type = (body.discount_type or "").strip().lower()
    bill_d_val = max(0.0, float(body.discount_value or 0.0))
    if bill_d_type == "pct":
        bill_discount = round(net_after_line_disc * min(100.0, bill_d_val) / 100.0, 2)
    elif bill_d_type == "flat":
        bill_discount = round(min(net_after_line_disc, bill_d_val), 2)
    else:
        bill_d_type = ""
        bill_d_val = 0.0
        bill_discount = 0.0

    total_discount = round((gross_subtotal - net_after_line_disc) + bill_discount, 2)

    # 3. Compute GST per line
    computed_lines = []
    subtotal = 0.0
    cgst_total = 0.0
    sgst_total = 0.0
    igst_total = 0.0

    for entry in pre_bill_lines:
        raw = entry["raw"]
        base = entry["line_after_disc"]
        share = (
            round(bill_discount * (base / net_after_line_disc), 2)
            if net_after_line_disc > 0 and bill_discount > 0
            else 0.0
        )
        taxable = round(max(0.0, base - share), 2)
        gst_rate = max(0.0, float(raw.gst_rate or 0.0))
        tax_amt = round(taxable * gst_rate / 100.0, 2)

        if interstate:
            cgst, sgst, igst = 0.0, 0.0, tax_amt
        else:
            cgst = round(tax_amt / 2.0, 2)
            sgst = round(tax_amt - cgst, 2)
            igst = 0.0

        line_total = round(taxable + cgst + sgst + igst, 2)
        subtotal = round(subtotal + taxable, 2)
        cgst_total = round(cgst_total + cgst, 2)
        sgst_total = round(sgst_total + sgst, 2)
        igst_total = round(igst_total + igst, 2)

        computed_lines.append(
            InvoiceLine(
                item_id=raw.item_id or None,
                name=entry["name"],
                item_type=raw.item_type,
                hsn_sac=(raw.hsn_sac or "").strip(),
                qty=entry["qty"],
                unit_price=entry["unit_price"],
                discount_type=entry["discount_type"],
                discount_value=entry["discount_value"],
                gst_rate=gst_rate,
                taxable=taxable,
                cgst=cgst,
                sgst=sgst,
                igst=igst,
                total=line_total,
            )
        )

    grand_total = round(subtotal + cgst_total + sgst_total + igst_total, 2)
    cash_amt = max(0.0, float(body.cash_amount or 0.0))
    upi_amt = max(0.0, float(body.upi_amount or 0.0))
    udhaar_amt = max(0.0, float(body.udhaar_amount or 0.0))

    if udhaar_amt > 0 and not (body.customer_phone or "").strip():
        raise HTTPException(400, detail="Customer phone is required when billing on Udhaar")

    # Release draft reservations on the linked job card before creating invoice
    job_card_doc = None
    if body.job_card_id:
        job_card_doc = await db.jobcards.find_one({"id": body.job_card_id})
        if job_card_doc:
            for item_id, res_qty in _part_qty_map(job_card_doc.get("draft_lines", [])).items():
                if res_qty > 0:
                    await db.inventory.update_one(
                        {"id": item_id},
                        {"$inc": {"reserved_qty": -res_qty}},
                    )

    inv = Invoice(
        invoice_no=await _next_invoice_no(),
        customer_name=(body.customer_name or "Walk-in Customer").strip(),
        customer_phone=(body.customer_phone or "").strip(),
        customer_state=(body.customer_state or shop.get("state") or "Jharkhand").strip(),
        customer_gstin=(body.customer_gstin or "").strip().upper(),
        vehicle_number=(body.vehicle_number or "").strip().upper(),
        job_card_id=body.job_card_id or None,
        lines=computed_lines,
        gross_subtotal=gross_subtotal,
        discount_type=bill_d_type,
        discount_value=bill_d_val,
        discount_total=total_discount,
        subtotal=subtotal,
        cgst_total=cgst_total,
        sgst_total=sgst_total,
        igst_total=igst_total,
        grand_total=grand_total,
        cash_amount=cash_amt,
        upi_amount=upi_amt,
        udhaar_amount=udhaar_amt,
        notes=(body.notes or "").strip(),
    )
    await db.invoices.insert_one(inv.model_dump())

    # Deduct physical stock only for existing inventory parts (custom items have item_id = None)
    for line in computed_lines:
        if line.item_id and line.item_type == "part" and line.qty > 0:
            inv_doc = await db.inventory.find_one({"id": line.item_id})
            if inv_doc:
                new_stock = round(max(0.0, float(inv_doc.get("stock", 0.0)) - line.qty), 2)
                await db.inventory.update_one(
                    {"id": line.item_id},
                    {"$set": {"stock": new_stock}},
                )
                await db.stock_movements.insert_one({
                    "id": new_id(),
                    "item_id": line.item_id,
                    "item_name": line.name,
                    "delta": -float(line.qty),
                    "reason": "invoice_sale",
                    "reference_id": inv.id,
                    "created_at": now_iso(),
                })

    if body.job_card_id:
        await db.jobcards.update_one(
            {"id": body.job_card_id},
            {
                "$set": {
                    "status": "invoiced",
                    "invoice_id": inv.id,
                    "draft_lines": [],
                    "updated_at": now_iso(),
                }
            },
        )

    return inv.model_dump()

class ReturnItemBody(BaseModel):
    line_index: int
    return_qty: float
    reason: str = "customer_return"

@router.post("/{invoice_id}/return")
async def return_invoice_item(invoice_id: str, body: ReturnItemBody, user=Depends(get_current_user)):
    inv = await db.invoices.find_one({"id": invoice_id})
    if not inv:
        raise HTTPException(404, detail="Invoice not found")

    lines = inv.get("lines", [])
    if body.line_index < 0 or body.line_index >= len(lines):
        raise HTTPException(400, detail="Invalid line index")

    line = lines[body.line_index]
    qty = float(line.get("qty", 0))
    ret_qty = float(body.return_qty)
    if ret_qty <= 0 or ret_qty > qty:
        raise HTTPException(400, detail=f"Return qty must be between 0.5 and {qty}")

    restocked = False
    # Only restock if linked to an inventory part (custom/manual parts have item_id = None)
    if line.get("item_id") and line.get("item_type") == "part":
        inv_doc = await db.inventory.find_one({"id": line["item_id"]})
        if inv_doc:
            new_stock = round(float(inv_doc.get("stock", 0.0)) + ret_qty, 2)
            await db.inventory.update_one(
                {"id": line["item_id"]},
                {"$set": {"stock": new_stock}},
            )
            await db.stock_movements.insert_one({
                "id": new_id(),
                "item_id": line["item_id"],
                "item_name": line["name"],
                "delta": ret_qty,
                "reason": "invoice_return",
                "reference_id": invoice_id,
                "created_at": now_iso(),
            })
            restocked = True

    refund_ratio = ret_qty / qty if qty > 0 else 0
    refund_amount = round(float(line.get("total", 0)) * refund_ratio, 2)

    await db.invoice_returns.insert_one({
        "id": new_id(),
        "invoice_id": invoice_id,
        "invoice_no": inv.get("invoice_no"),
        "item_id": line.get("item_id"),
        "item_name": line.get("name"),
        "return_qty": ret_qty,
        "refund_amount": refund_amount,
        "restocked": restocked,
        "reason": body.reason,
        "created_at": now_iso(),
    })

    return {
        "ok": True,
        "restocked": restocked,
        "refund_amount": refund_amount,
        "message": (
            f"Returned {ret_qty} × {line['name']} (Restocked in inventory)"
            if restocked
            else f"Returned {ret_qty} × {line['name']} (Custom item — inventory unchanged)"
        ),
    }