from main import credit_cost, rewrite_media, CREDIT_PACKS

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
