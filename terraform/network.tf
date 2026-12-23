# Dedicated VPC so runners never share a network with other workloads (and deploys do not depend on a
# default VPC existing). Public subnets + no NAT gateway keeps cost near zero; tasks have no inbound
# rules. The free S3 gateway endpoint keeps cache/result traffic off the internet.
data "aws_availability_zones" "available" {
  state = "available"
}

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, min(3, length(data.aws_availability_zones.available.names)))
}

resource "aws_vpc" "runners" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "ci-runners" }
}

# Nothing may use the VPC's default security group.
resource "aws_default_security_group" "runners" {
  vpc_id = aws_vpc.runners.id
}

resource "aws_internet_gateway" "runners" {
  vpc_id = aws_vpc.runners.id
  tags   = { Name = "ci-runners" }
}

resource "aws_subnet" "public" {
  count             = length(local.azs)
  vpc_id            = aws_vpc.runners.id
  cidr_block        = cidrsubnet(var.vpc_cidr, 4, count.index)
  availability_zone = local.azs[count.index]
  tags              = { Name = "ci-runners-public-${local.azs[count.index]}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.runners.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.runners.id
  }
  tags = { Name = "ci-runners-public" }
}

resource "aws_route_table_association" "public" {
  count          = length(aws_subnet.public)
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.runners.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.public.id]
}
