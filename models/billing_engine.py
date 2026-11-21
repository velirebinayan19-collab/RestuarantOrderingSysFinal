def compute_bill(subtotal: float, discount_pct: float = 0.0, discount_fixed: float = 0.0,
                 service_charge_pct: float = 0.0, vat_pct: float = 0.0, amount_paid: float = 0.0) -> dict:
    pct_discount = subtotal * (max(0.0, discount_pct) / 100.0)
    total_discount = min(subtotal, pct_discount + max(0.0, discount_fixed))
    discounted_subtotal = max(0.0, subtotal - total_discount)
    service_charge = discounted_subtotal * (max(0.0, service_charge_pct) / 100.0)
    vat_amount = (discounted_subtotal + service_charge) * (max(0.0, vat_pct) / 100.0)
    grand_total = round(discounted_subtotal + service_charge + vat_amount, 2)
    change_due = round(max(0.0, amount_paid - grand_total), 2)
    return {
        "subtotal": round(subtotal, 2),
        "discount": round(total_discount, 2),
        "service_charge": round(service_charge, 2),
        "vat": round(vat_amount, 2),
        "grand_total": grand_total,
        "amount_paid": round(amount_paid, 2),
        "change_due": change_due,
    }
