# AI Gateway — Suggested Commands

## Running the Gateway

### Development
    python gateway.py
    
Runs the FastAPI server on port 9000 (or GATEWAY_PORT env var).

### Production (Podman)
    ./run.sh
    
Builds Podman image, starts pod (gateway + PostgreSQL), opens port 9000.

## Testing

### Run all tests
    pytest

### Run specific test file
    pytest tests/test_guardrails_engine.py

### Run with markers
    pytest -m backend    # requires Claude CLI
    pytest -m e2e       # requires running gateway on localhost:9000

## Database

### PostgreSQL (sidecar in pod)
    psql -h host.containers.internal -p 5432 -U postgres -d ai_gateway

## Development Utilities

### Check port is in use
    lsof -i :9000

### Kill process on port
    kill $(lsof -t -i :9000)
