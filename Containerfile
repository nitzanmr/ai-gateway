FROM node:22-slim

# Install Python + build tools (gcc/python3-dev needed for asyncpg compilation fallback)
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip python3-venv gcc python3-dev \
    && rm -rf /var/lib/apt/lists/*

# Install Claude CLI and Gemini CLI globally
RUN npm install -g @anthropic-ai/claude-code @google/gemini-cli

WORKDIR /app

# Python deps — install CPU-only torch first so downstream deps (chromadb, transformers)
# don't trigger the default CUDA build (~2.5 GB) on Linux.
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    python3 -m venv /venv && \
    /venv/bin/pip install --timeout 120 \
        "torch==2.5.1" --index-url https://download.pytorch.org/whl/cpu && \
    /venv/bin/pip install --timeout 120 -r requirements.txt

# Download pre-built ONNX injection classifier (baked into image — no runtime download)
# huggingface_hub is already installed as a transformers dependency.
RUN /venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('protectai/deberta-v3-base-injection-onnx', local_dir='/app/models/injection'); print('DeBERTa ONNX injection classifier ready')"

# Download pre-built ONNX embedding model directly from HuggingFace (no PyTorch/CUDA needed).
# sentence-transformers/all-MiniLM-L6-v2 ships onnx/model.onnx in its repo.
RUN /venv/bin/python -c "\
from huggingface_hub import snapshot_download; \
import shutil, os; \
snapshot_download('sentence-transformers/all-MiniLM-L6-v2', local_dir='/app/models/embeddings', \
    allow_patterns=['onnx/model.onnx', 'tokenizer*.json', 'vocab.txt', 'config.json', 'special_tokens_map.json']); \
shutil.move('/app/models/embeddings/onnx/model.onnx', '/app/models/embeddings/model.onnx'); \
os.rmdir('/app/models/embeddings/onnx'); \
print('Embedding model ready')"

# ChromaDB persistence directory (mount a volume here to persist across restarts)
RUN mkdir -p /app/data/embeddings

COPY gateway.py .
COPY src/ src/
COPY agents/ agents/

# ~/.claude and ~/.gemini mounted at runtime (OAuth credentials)
ENV CLAUDE_BIN=claude
ENV GEMINI_BIN=gemini
ENV GATEWAY_PORT=9000
ENV TOKENIZERS_PARALLELISM=false

EXPOSE 9000

CMD ["/venv/bin/python", "gateway.py"]
