from fastapi import APIRouter, Depends, Query
from app.database import db
from app.config import settings
from app.utils.auth import get_current_user
from datetime import datetime, timedelta, timezone
from typing import Optional

router = APIRouter(prefix="/reports", tags=["Reports"])
IST = timezone(timedelta(hours=5, minutes=30))

@router.get("/gstr1")
async def gstr1(month: str, user=Depends(get_current_user)):
    invoices = await db.invoices.find({"created_at": {"$regex": f"^{month}"}}, {"_id": 0}).to_list(5000)
    rows = []
    total_taxable, total_cgst, total_sgst, total_igst, total = 0.0, 0.0, 0.0, 0.0, 0.0
    for inv in invoices:
        rows.append({
            "invoice_no": inv["invoice_no"],
            "date": inv["created_at"][:10],
            "customer_name": inv["customer_name"],
            "customer_gstin": inv.get("customer_gstin", ""),
            "customer_state": inv.get("customer_state", ""),
            "taxable": inv["subtotal"],
            "cgst": inv["cgst_total"],
            "sgst": inv["sgst_total"],
            "igst": inv["igst_total"],
            "total": inv["grand_total"],
        })
        total_taxable += inv["subtotal"]
        total_cgst += inv["cgst_total"]
        total_sgst += inv["sgst_total"]
        total_igst += inv["igst_total"]
        total += inv["grand_total"]
    return {
        "rows": rows,
        "totals": {
            "taxable": round(total_taxable, 2),
            "cgst": round(total_cgst, 2),
            "sgst": round(total_sgst, 2),
            "igst": round(total_igst, 2),
            "total": round(total, 2),
        },
    }

@router.get("/gstr3b")
async def gstr3b(month: str, user=Depends(get_current_user)):
    invoices = await db.invoices.find({"created_at": {"$regex": f"^{month}"}}, {"_id": 0}).to_list(5000)
    outward_taxable = round(sum(i["subtotal"] for i in invoices), 2)
    outward_cgst = round(sum(i["cgst_total"] for i in invoices), 2)
    outward_sgst = round(sum(i["sgst_total"] for i in invoices), 2)
    outward_igst = round(sum(i["igst_total"] for i in invoices), 2)
    return {
        "month": month,
        "outward_supplies": {
            "taxable": outward_taxable,
            "cgst": outward_cgst,
            "sgst": outward_sgst,
            "igst": outward_igst,
            "total_tax": round(outward_cgst + outward_sgst + outward_igst, 2),
        },
    }

@router.get("/gstr1.json")
async def gstr1_portal_json(month: str, user=Depends(get_current_user)):
    invoices = await db.invoices.find({"created_at": {"$regex": f"^{month}"}}, {"_id": 0}).to_list(5000)
    b2b, b2cs = [], {}
    for inv in invoices:
        if inv.get("customer_gstin"):
            b2b.append({
                "ctin": inv["customer_gstin"],
                "inv": [{
                    "inum": inv["invoice_no"],
                    "idt": inv["created_at"][:10],
                    "val": inv["grand_total"],
                    "pos": inv.get("customer_state", ""),
                    "rchrg": "N",
                    "inv_typ": "R",
                    "itms": [
                        {
                            "num": i + 1,
                            "itm_det": {
                                "txval": l["taxable"],
                                "rt": l["gst_rate"],
                                "camt": l["cgst"],
                                "samt": l["sgst"],
                                "iamt": l["igst"],
                                "csamt": 0,
                            },
                        }
                        for i, l in enumerate(inv["lines"])
                    ],
                }],
            })
        else:
            key = f"{inv.get('customer_state','JH')}-{inv['lines'][0]['gst_rate'] if inv['lines'] else 18}"
            row = b2cs.setdefault(key, {
                "sply_ty": "INTRA" if inv["cgst_total"] > 0 else "INTER",
                "pos": inv.get("customer_state", ""),
                "rt": inv["lines"][0]["gst_rate"] if inv["lines"] else 18,
                "typ": "OE",
                "txval": 0.0,
                "camt": 0.0,
                "samt": 0.0,
                "iamt": 0.0,
                "csamt": 0.0,
            })
            row["txval"] = round(row["txval"] + inv["subtotal"], 2)
            row["camt"] = round(row["camt"] + inv["cgst_total"], 2)
            row["samt"] = round(row["samt"] + inv["sgst_total"], 2)
            row["iamt"] = round(row["iamt"] + inv["igst_total"], 2)
    return {
        "gstin": settings.SHOP_INFO["gstin"],
        "fp": month.replace("-", ""),
        "gt": round(sum(i["grand_total"] for i in invoices), 2),
        "cur_gt": round(sum(i["grand_total"] for i in invoices), 2),
        "b2b": b2b,
        "b2cs": list(b2cs.values()),
    }

def _date_range_iso(start_date: Optional[str], end_date: Optional[str]):
    now_ist = datetime.now(IST)
    s = start_date or now_ist.replace(day=1).strftime("%Y-%m-%d")
    e = end_date or now_ist.strftime("%Y-%m-%d")
    return s, e


@router.get("/summary")
async def reports_summary(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    user=Depends(get_current_user),
):
    s, e = _date_range_iso(start_date, end_date)
    invs = await db.invoices.find({"created_at": {"$gte": s, "$lte": f"{e}T23:59:59"}}, {"_id": 0}).to_list(5000)
    exps = await db.expenses.find({"date": {"$gte": s, "$lte": e}}, {"_id": 0}).to_list(5000)
    purchases = await db.purchases.find({"created_at": {"$gte": s, "$lte": f"{e}T23:59:59"}}, {"_id": 0}).to_list(5000)
    returns = await db.invoice_returns.find({"created_at": {"$gte": s, "$lte": f"{e}T23:59:59"}}, {"_id": 0}).to_list(2000)

    total_sales = round(sum(float(i.get("grand_total", 0)) for i in invs), 2)
    total_taxable = round(sum(float(i.get("subtotal", 0)) for i in invs), 2)
    total_cgst = round(sum(float(i.get("cgst_total", 0)) for i in invs), 2)
    total_sgst = round(sum(float(i.get("sgst_total", 0)) for i in invs), 2)
    total_igst = round(sum(float(i.get("igst_total", 0)) for i in invs), 2)
    total_cash = round(sum(float(i.get("cash_amount", 0)) for i in invs), 2)
    total_upi = round(sum(float(i.get("upi_amount", 0)) for i in invs), 2)
    total_udhaar = round(sum(float(i.get("udhaar_amount", 0)) for i in invs), 2)
    total_expenses = round(sum(float(x.get("amount", 0)) for x in exps), 2)
    total_purchases = round(sum(float(p.get("total", 0)) for p in purchases), 2)
    total_returns = round(sum(float(r.get("refund_amount", 0)) for r in returns), 2)

    # Balance Sheet Snapshot
    all_parts = await db.inventory.find({"item_type": "part"}, {"_id": 0}).to_list(5000)
    inventory_value = round(
        sum(float(p.get("stock", 0)) * float(p.get("unit_price", 0)) for p in all_parts), 2
    )
    suppliers = await db.suppliers.find({}, {"_id": 0}).to_list(500)
    total_payables = round(sum(float(sup.get("payable_balance", 0)) for sup in suppliers), 2)
    all_udhaar_agg = await db.invoices.aggregate([
        {"$group": {"_id": None, "total": {"$sum": "$udhaar_amount"}}}
    ]).to_list(1)
    total_receivables = round(all_udhaar_agg[0]["total"], 2) if all_udhaar_agg else 0.0

    net_profit = round(total_sales - total_returns - total_purchases - total_expenses, 2)

    return {
        "range": {"start_date": s, "end_date": e},
        "ledger": {
            "invoice_count": len(invs),
            "total_sales": total_sales,
            "cash_collected": total_cash,
            "upi_collected": total_upi,
            "udhaar_issued": total_udhaar,
            "total_returns": total_returns,
        },
        "gst": {
            "taxable_value": total_taxable,
            "cgst": total_cgst,
            "sgst": total_sgst,
            "igst": total_igst,
            "total_gst": round(total_cgst + total_sgst + total_igst, 2),
        },
        "expenses": {
            "count": len(exps),
            "total": total_expenses,
            "items": exps,
        },
        "balance_sheet": {
            "assets": {
                "inventory_value": inventory_value,
                "receivables_udhaar": total_receivables,
            },
            "liabilities": {
                "supplier_payables": total_payables,
            },
            "net_profit_period": net_profit,
            "purchases_period": total_purchases,
        },
    }


@router.get("/udhaar")
async def udhaar_report(user=Depends(get_current_user)):
    pipeline = [
        {"$match": {"udhaar_amount": {"$gt": 0}}},
        {"$group": {
            "_id": {"$ifNull": ["$customer_phone", ""]},
            "name": {"$last": "$customer_name"},
            "pending": {"$sum": "$udhaar_amount"},
            "invoices": {"$sum": 1},
            "oldest_date": {"$min": "$created_at"},
        }},
        {"$sort": {"pending": -1}},
    ]
    rows = []
    async for d in db.invoices.aggregate(pipeline):
        rows.append({
            "phone": d["_id"],
            "name": d["name"],
            "pending": round(float(d["pending"]), 2),
            "invoice_count": d["invoices"],
            "oldest_date": (d["oldest_date"] or "")[:10],
        })
    return {"total_pending": round(sum(r["pending"] for r in rows), 2), "rows": rows}


@router.get("/attendance")
async def attendance_report(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    staff_id: Optional[str] = Query(None),
    user=Depends(get_current_user),
):
    s, e = _date_range_iso(start_date, end_date)
    q = {"date": {"$gte": s, "$lte": e}}
    if staff_id:
        q["staff_id"] = staff_id
    rows = await db.attendance.find(q, {"_id": 0}).sort("date", -1).to_list(2000)
    return {"range": {"start_date": s, "end_date": e}, "rows": rows}


@router.get("/staff-salary")
async def staff_salary_report(user=Depends(get_current_user)):
    staff_list = await db.staff.find({}, {"_id": 0}).to_list(200)
    return {    
        "total_monthly_base": round(sum(float(s.get("base_salary", 0)) for s in staff_list), 2),
        "rows": staff_list,
    }