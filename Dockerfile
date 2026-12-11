# GraphReview review service (stub stage: the FastAPI app is not implemented yet).
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt pyproject.toml README.md ./
COPY src/ src/

RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir .

ENV GRAPHREVIEW_DB=/data/graphreview.db
VOLUME ["/data"]

EXPOSE 8000
CMD ["python", "-m", "graphreview", "--help"]
