from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context
import os
import queue
import threading
import time
import uuid
import concurrent.futures
import atexit

from design_agent import DesignSystemAgent
from downloader import WebsiteDownloader, get_site_name, robust_rmtree

app = Flask(__name__)

DOWNLOAD_FOLDER = "downloads"
SESSION_TTL_SECONDS = 1800

os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)

message_queues = {}
download_results = {}
IS_SHUTTING_DOWN = False


def mark_shutting_down():
    global IS_SHUTTING_DOWN
    IS_SHUTTING_DOWN = True


atexit.register(mark_shutting_down)


def cleanup_downloads_folder():
    """Remove leftover files and folders from the downloads directory."""
    try:
        for item in os.listdir(DOWNLOAD_FOLDER):
            item_path = os.path.join(DOWNLOAD_FOLDER, item)
            if os.path.isfile(item_path):
                os.remove(item_path)
            elif os.path.isdir(item_path):
                robust_rmtree(item_path)
        print("Downloads folder cleaned successfully")
    except Exception as exc:
        print(f"Error while cleaning downloads folder: {exc}")


def cleanup_abandoned_sessions():
    """Remove completed sessions and their files after a grace period."""
    while True:
        time.sleep(300)
        current_time = time.time()
        sessions_to_remove = []

        for session_id, result in list(download_results.items()):
            if result.get("status") != "complete":
                continue

            created_at = result.get("created_at")
            if not created_at:
                continue

            if current_time - created_at <= SESSION_TTL_SECONDS:
                continue

            file_path = result.get("file_path")
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                    print(f"Removed expired file: {os.path.basename(file_path)}")
                except Exception:
                    pass

            root_dir = result.get("root_dir")
            if root_dir and os.path.exists(root_dir):
                try:
                    robust_rmtree(root_dir)
                except Exception:
                    pass
            sessions_to_remove.append(session_id)

        for session_id in sessions_to_remove:
            message_queues.pop(session_id, None)
            download_results.pop(session_id, None)


def process_download(session_id, url):
    """Background download process."""
    if IS_SHUTTING_DOWN:
        return

    q = message_queues[session_id]
    download_dir = os.path.join(DOWNLOAD_FOLDER, session_id)

    def log_callback(message):
        if IS_SHUTTING_DOWN:
            return
        download_results.setdefault(session_id, {}).setdefault("logs", []).append(message)
        q.put(message)

    try:
        print(f"Starting download for {url} (session {session_id})")
        download_results[session_id]["stage"] = "analyzing"
        downloader = WebsiteDownloader(url, download_dir, log_callback=log_callback)
        q.put("Iniciando analise do site...")
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(downloader.process)
                try:
                    success = future.result(timeout=180)
                except concurrent.futures.TimeoutError:
                    q.put("Tempo limite excedido ao analisar o site (180s).")
                    download_results[session_id] = {
                        "status": "error",
                        "error": "Timeout while analyzing site",
                        "stage": "analysis_timeout",
                        "logs": download_results.get(session_id, {}).get("logs", []),
                    }
                    return
        except RuntimeError as executor_error:
            if IS_SHUTTING_DOWN:
                return
            q.put(f"Falha interna ao iniciar tarefa: {executor_error}")
            download_results[session_id] = {
                "status": "error",
                "error": str(executor_error),
                "stage": "executor_error",
                "logs": download_results.get(session_id, {}).get("logs", []),
            }
            return

        if not success:
            q.put("Falha no download")
            download_results[session_id] = {
                "status": "error",
                "error": "Failed to download site",
                "stage": "analysis_failed",
                "logs": download_results.get(session_id, {}).get("logs", []),
            }
            return

        output_file = os.path.join(download_dir, "index.html")
        download_filename = f"{get_site_name(url)}.html"
        download_results[session_id]["stage"] = "preparing_file"
        q.put("Preparando arquivo final...")
        download_results[session_id] = {
            "status": "complete",
            "file_path": output_file,
            "filename": download_filename,
            "created_at": time.time(),
            "stage": "complete",
            "root_dir": download_dir,
            "logs": download_results.get(session_id, {}).get("logs", []),
        }
        q.put("Download pronto!")
    except Exception as exc:
        print(f"Fatal error in process_download: {exc}")
        q.put(f"Erro: {exc}")
        download_results[session_id] = {
            "status": "error",
            "error": str(exc),
            "stage": "error",
            "logs": download_results.get(session_id, {}).get("logs", []),
        }
        try:
            if os.path.exists(download_dir):
                robust_rmtree(download_dir)
        except Exception:
            pass


cleanup_downloads_folder()
cleanup_thread = threading.Thread(target=cleanup_abandoned_sessions, daemon=True)
cleanup_thread.start()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/start-download", methods=["POST"])
def start_download():
    """Start download process and return session ID for SSE."""
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    if not url:
        return jsonify({"error": "URL is required"}), 400

    session_id = str(uuid.uuid4())
    message_queues[session_id] = queue.Queue()
    download_results[session_id] = {
        "status": "processing",
        "file_path": None,
        "filename": None,
        "stage": "queued",
        "root_dir": None,
        "logs": [],
    }

    thread = threading.Thread(target=process_download, args=(session_id, url), daemon=False)
    thread.start()
    return jsonify({"session_id": session_id})


@app.route("/upload-design", methods=["POST"])
def upload_design():
    """Upload an HTML file and generate a design system from it."""
    if "file" not in request.files:
        return jsonify({"error": "No file part"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "No selected file"}), 400

    if not file.filename.lower().endswith(".html"):
        return jsonify({"error": "Invalid file type. Please upload an HTML file."}), 400

    session_id = str(uuid.uuid4())
    upload_dir = os.path.join(DOWNLOAD_FOLDER, session_id)
    output_path = os.path.join(upload_dir, "design-system.html")
    os.makedirs(upload_dir, exist_ok=True)

    try:
        file_path = os.path.join(upload_dir, "reference.html")
        file.save(file_path)

        with open(file_path, "r", encoding="utf-8") as handle:
            html_content = handle.read()

        agent = DesignSystemAgent()
        success, message = agent.run(html_content, output_path)

        if not success:
            return jsonify({"error": message}), 500

        download_results[session_id] = {
            "status": "complete",
            "file_path": output_path,
            "filename": "design-system.html",
            "created_at": time.time(),
            "stage": "complete",
            "root_dir": upload_dir,
            "logs": [message],
        }
        return jsonify({"session_id": session_id, "message": "Design system generated!"})
    except UnicodeDecodeError:
        return jsonify(
            {
                "error": "Nao foi possivel ler o HTML enviado. Salve o arquivo em UTF-8 e tente novamente."
            }
        ), 400
    except Exception as exc:
        return jsonify({"error": f"Erro ao processar o HTML: {exc}"}), 500


@app.route("/stream/<session_id>")
def stream(session_id):
    """SSE endpoint for log streaming."""

    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }

    @stream_with_context
    def generate():
        if session_id not in message_queues:
            yield "data: Sessao nao encontrada\n\n"
            return

        q = message_queues[session_id]
        while True:
            try:
                message = q.get(timeout=15)
                yield f"data: {message}\n\n"

                result = download_results.get(session_id, {})
                if result.get("status") in {"complete", "error"}:
                    yield f"event: done\ndata: {result['status']}\n\n"
                    break
            except queue.Empty:
                result = download_results.get(session_id, {})
                if result.get("status") in {"complete", "error"}:
                    yield f"event: done\ndata: {result['status']}\n\n"
                    break
                yield ": keepalive\n\n"

    return Response(generate(), mimetype="text/event-stream", headers=headers)


@app.route("/download-status/<session_id>")
def download_status(session_id):
    """Return the current status for a download session."""
    result = download_results.get(session_id)
    if not result:
        return jsonify({"status": "missing", "ready": False}), 200

    response = {
        "status": result.get("status", "missing"),
        "filename": result.get("filename"),
        "ready": False,
        "stage": result.get("stage", "unknown"),
        "logs": result.get("logs", []),
    }
    file_path = result.get("file_path")
    if file_path and os.path.exists(file_path) and result.get("status") == "complete":
        response["ready"] = True

    if result.get("error"):
        response["error"] = result["error"]

    return jsonify(response)


@app.route("/download-file/<session_id>")
def download_file(session_id):
    """Download the generated file."""
    result = download_results.get(session_id)
    if not result or result.get("status") != "complete":
        return "File not ready", 404

    file_path = result.get("file_path")
    filename = result.get("filename")
    if not file_path or not os.path.exists(file_path):
        return "File not found", 404

    try:
        result["last_downloaded_at"] = time.time()
        return send_file(file_path, as_attachment=True, download_name=filename)
    except Exception as exc:
        print(f"Error sending file: {exc}")
        return "Error sending file", 500


if __name__ == "__main__":
    app.run(debug=True, port=5001, threaded=True, use_reloader=False)
