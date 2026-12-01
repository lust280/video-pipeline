from main import credit_cost, rewrite_media, CREDIT_PACKS, parse_free_emails, is_free_email, public_user

def test_credit_cost():
    assert credit_cost(5) == 1
    assert credit_cost(6) == 2
    assert credit_cost(10) == 2
    assert credit_cost(11) == 3
    assert credit_cost(60) == 12
    assert credit_cost(0) == 1

def test_rewrite_media():
    out = rewrite_media({
        "id": "abc",
        "url": "https://pod.example/media/abc/video.mp4",
        "downloadUrl": "https://pod.example/media/abc/download.mp4",
        "poster": "https://pod.example/media/abc/poster.jpg",
        "imageUrl": "https://pod.example/media/abc/image.png",
    })
    assert out["url"] == "/api/media/abc/video"
    assert out["downloadUrl"] == "/api/media/abc/download"
    assert out["poster"] == "/api/media/abc/poster"
    assert out["imageUrl"] == "/api/media/abc/image"

def test_packs():
    assert set(CREDIT_PACKS) == {"starter", "studio", "pro"}

def test_free_emails():
    emails = parse_free_emails(" culiuc.andrei1@gmail.com, Other@Example.com , ")
    assert emails == {"culiuc.andrei1@gmail.com", "other@example.com"}
    assert parse_free_emails("") == set()
    assert parse_free_emails("   ,  ") == set()
    assert is_free_email("culiuc.andrei1@gmail.com", emails)
    assert is_free_email("Culiuc.Andrei1@Gmail.com", emails)
    assert not is_free_email("someone@else.com", emails)
    assert not is_free_email(None, emails)
    assert not is_free_email("", emails)
    pub = public_user({"id": 1, "email": "culiuc.andrei1@gmail.com", "name": "A", "picture": None, "credits": 0})
    # public_user reads LIVE env; only assert the helper used by generate/me
    assert is_free_email(pub["email"], emails)
