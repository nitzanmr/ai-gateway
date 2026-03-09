FROM node:22-slim

# Install Python + build tools (gcc/python3-dev needed for asyncpg compilation fallback)
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip python3-venv gcc python3-dev \
    && rm -rf /var/lib/apt/lists/*

# Install Claude CLI and Gemini CLI globally
RUN npm install -g @anthropic-ai/claude-code @google/gemini-cli

WORKDIR /app

# Python deps
COPY requirements.txt .
RUN python3 -m venv /venv && /venv/bin/pip install --no-cache-dir -r requirements.txt

# Download pre-built ONNX injection classifier (baked into image — no runtime download)
# huggingface_hub is already installed as a transformers dependency.
RUN /venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('protectai/deberta-v3-base-injection-onnx', local_dir='/app/models/injection'); print('DeBERTa ONNX injection classifier ready')"

COPY gateway.py .
COPY src/ src/

# ~/.claude and ~/.gemini mounted at runtime (OAuth credentials)
ENV CLAUDE_BIN=claude
ENV GEMINI_BIN=gemini
ENV GATEWAY_PORT=9000
ENV TOKENIZERS_PARALLELISM=false

EXPOSE 9000

CMD ["/venv/bin/python", "gateway.py"]
