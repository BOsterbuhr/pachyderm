# CPU inference on the local ARM worker, no network access required after build.
FROM ghcr.io/ggml-org/llama.cpp@sha256:39d531ef01cf30b251ab62fcab590bd8476e8a47f03f371ac6b0830859759365
COPY qwen.gguf /models/qwen.gguf
RUN echo "74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db  /models/qwen.gguf" | sha256sum -c -
USER 1000:1000
ENTRYPOINT ["/app/llama-server"]
CMD ["--model","/models/qwen.gguf","--alias","qwen-local","--host","127.0.0.1","--port","18450","--parallel","1","--ctx-size","8192","--threads","1","--threads-batch","1","--no-webui"]
