# The Sprint 0 acceptance image supplies Python 3.13 and the existing test tools.
# Build with docker/measurement as context: never send project data or secrets.
FROM kf-sprint0-tests:local
ENV OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
RUN python -m pip install --no-cache-dir --only-binary=:all: \
    numpy==2.3.5 scipy==1.16.3 scikit-learn==1.7.2 tiktoken==0.12.0 \
    'yt-dlp[default]==2026.12.12' deno==2.9.9
