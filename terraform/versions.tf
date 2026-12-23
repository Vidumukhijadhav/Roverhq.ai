terraform {
  required_version = ">= 1.10"
  required_providers {
    aws     = { source = "hashicorp/aws", version = ">= 5.70, < 7.0" }
    archive = { source = "hashicorp/archive", version = ">= 2.4" }
    random  = { source = "hashicorp/random", version = ">= 3.5" }
  }
  # Remote, encrypted, locked state (state contains secrets). deploy.sh creates the bucket and passes
  # -backend-config; for CI validation use `terraform init -backend=false`.
  backend "s3" {}
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "ci-runners", ManagedBy = "terraform" }
  }
}
