terraform {
  required_version = ">= 1.5"
  required_providers {
    aws     = { source = "hashicorp/aws", version = ">= 5.70, < 7.0" }
    archive = { source = "hashicorp/archive", version = ">= 2.4" }
    random  = { source = "hashicorp/random", version = ">= 3.5" }
  }
  # Production: use a remote, encrypted, locked state backend. State contains secrets.
  # Copy backend.tf.example to backend.tf and fill it in.
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "ci-runners", ManagedBy = "terraform" }
  }
}
