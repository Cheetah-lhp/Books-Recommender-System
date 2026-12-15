FROM python:3.11-slim

ARG INSTALL_TRAIN=0
ARG INSTALL_SESSION=0

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && if [ "$INSTALL_SESSION" = "1" ]; then \
         apt-get install -y --no-install-recommends libgomp1; \
       fi \
    && if [ "$INSTALL_TRAIN" = "1" ]; then \
         apt-get install -y --no-install-recommends openjdk-21-jre-headless; \
       fi \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1
ENV JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64
# One BLAS thread per process: the model runs multiple uvicorn workers.
ENV OMP_NUM_THREADS=1
ENV MKL_NUM_THREADS=1
ENV OPENBLAS_NUM_THREADS=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY model/books_recommender ./model/books_recommender
RUN --mount=type=cache,target=/root/.cache/pip \
    if [ "$INSTALL_TRAIN" = "1" ]; then \
      python -c "import subprocess,sys,tomllib; p=tomllib.load(open('pyproject.toml','rb'))['project']; subprocess.check_call([sys.executable,'-m','pip','install',*p['dependencies'],*p['optional-dependencies']['train'],*p['optional-dependencies']['serve']])"; \
    else \
      python -c "import subprocess,sys,tomllib; p=tomllib.load(open('pyproject.toml','rb'))['project']; subprocess.check_call([sys.executable,'-m','pip','install',*p['dependencies'],*p['optional-dependencies']['serve']])"; \
    fi \
    && pip install --no-deps .
# Session hybrid needs CPU-only torch and LightGBM (libgomp). Off => /session/recommend reports 503 and the web hides the row.
RUN --mount=type=cache,target=/root/.cache/pip \
    if [ "$INSTALL_SESSION" = "1" ]; then \
      python -c "import subprocess,sys,tomllib; p=tomllib.load(open('pyproject.toml','rb'))['project']; subprocess.check_call([sys.executable,'-m','pip','install','--extra-index-url','https://download.pytorch.org/whl/cpu',*p['optional-dependencies']['session-serve']])"; \
    fi
COPY scripts/setup_demo.py ./scripts/setup_demo.py
COPY scripts/setup_model_bundle.py ./scripts/setup_model_bundle.py
COPY model/entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
