# Run from the repository root so the build can copy inh-contracts.
group "default" {
  targets = ["ingestion"]
}

target "ingestion" {
  context    = "."
  dockerfile = "services/inh-ingestion-svc/Dockerfile"
  tags       = ["ingestion:local"]
}

target "ingestion-asr" {
  inherits = ["ingestion"]
  args = {
    WITH_ASR = "1"
  }
  tags = ["ingestion:asr"]
}
