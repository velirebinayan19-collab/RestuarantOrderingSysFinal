from config import Config
from models.billing_engine import compute_bill

def test_velire_restaurant_pink_grey_theme():
    assert Config.RESTAURANT_NAME == "Velire Restaurant"
    assert Config.THEME_PRIMARY == "#be185d"
    assert Config.THEME_SECONDARY == "#4b5563"

def test_compute_bill():
    res = compute_bill(subtotal=300.0, discount_pct=10.0, vat_pct=12.0, amount_paid=400.0)
    assert res["grand_total"] == 302.4
    assert res["change_due"] == 97.6
