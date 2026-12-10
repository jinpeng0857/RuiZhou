from fastapi.testclient import TestClient

from qy_rag.api.main import app


def test_root_serves_chat_page_without_credentials():
    response = TestClient(app).get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "/web/styles.css" in response.text
    assert "/web/app.js" in response.text
    assert "data:image/svg+xml" in response.text
    assert 'id="question-form"' in response.text
    assert 'id="question-input"' in response.text


def test_chat_assets_use_answer_response_contract_and_safe_rendering():
    client = TestClient(app)
    css = client.get("/web/styles.css")
    script = client.get("/web/app.js")

    assert css.status_code == 200
    assert script.status_code == 200
    assert "fetch(\"/answer/stream\"" in script.text
    assert "fetch(\"/health\")" in script.text
    assert "generation_authentication_failed" in script.text
    assert "generation_model_not_found" in script.text
    assert "invalid_answer_citations" in script.text
    assert "process-panel" in script.text
    assert "process-panel" in css.text
    assert "createTextNode" in script.text
    assert "noopener noreferrer" in script.text
    assert "innerHTML" not in script.text
    assert "localStorage" not in script.text
    assert "sessionStorage" not in script.text
    assert 'document.createElement("details")' in script.text
    assert "image.evidence_ranks.map" in script.text
    image_renderer = script.text.split("function renderImages(", 1)[1].split("function renderResponse(", 1)[0]
    assert 'details.open = true' not in image_renderer
