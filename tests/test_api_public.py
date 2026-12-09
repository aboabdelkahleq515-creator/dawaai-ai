"""
Tests for static routes, health, and admin moderation flow.
"""
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)

def test_static_index_serving():
    response = client.get("/")
    assert response.status_code == 200
    assert "دوائي" in response.text
    assert "Dawaa'i AI" in response.text

def test_spa_routes_serve_index():
    for route in ["/search", "/scan", "/leaflet", "/assistant", "/login", "/about", "/admin"]:
        res = client.get(route)
        assert res.status_code == 200
        assert "Dawaa'i AI" in res.text

def test_admin_reviews_unauthorized_for_regular_user():
    # Login as regular user
    user_res = client.post("/api/auth/demo-login", json={"email": "regular@example.com", "full_name": "Regular User"})
    token = user_res.json()["access_token"]
    
    # Try accessing admin endpoint
    admin_res = client.get("/api/reviews/admin", headers={"Authorization": f"Bearer {token}"})
    assert admin_res.status_code == 403  # Forbidden!

def test_admin_reviews_authorized_for_admin_user():
    # Login as regular user via demo-login (non-prod) and promote in DB to verify server-side role check
    admin_login = client.post("/api/auth/demo-login", json={"email": "admin@dawaai.ai", "full_name": "Admin Supervisor"})
    assert admin_login.status_code == 200
    admin_data = admin_login.json()
    from app.database import get_db
    with get_db() as conn:
        conn.execute("UPDATE users SET role = 'admin' WHERE id = ?;", (admin_data["user"]["id"],))
    admin_token = admin_data["access_token"]

    # Access admin endpoint
    admin_res = client.get("/api/reviews/admin", headers={"Authorization": f"Bearer {admin_token}"})
    assert admin_res.status_code == 200
    assert isinstance(admin_res.json(), list)

def test_categories_endpoint():
    response = client.get("/api/medicines/categories")
    assert response.status_code == 200
    cats = response.json()
    assert len(cats) >= 5
    assert any("Analgesics" in c["category_en"] for c in cats)
