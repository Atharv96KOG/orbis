provider "aws" {
  region = "us-east-1"
}

provider "aws" {
  alias  = "west"
  region = "us-west-2"
}

resource "aws_vpc" "main" {
  cidr_block = "10.0.0.0/16"
}

resource "aws_subnet" "private" {
  vpc_id     = aws_vpc.main.id
  cidr_block = cidrsubnet(aws_vpc.main.cidr_block, 8, 1)
}

resource "aws_instance" "web" {
  count         = 2
  ami           = data.aws_ami.ubuntu.id
  instance_type = var.instance_type
  subnet_id     = aws_subnet.private.id

  tags = {
    Name = "web-${count.index}"
  }
}

resource "aws_s3_bucket" "logs" {
  provider = aws.west
  bucket   = "acme-logs"
}

data "aws_ami" "ubuntu" {
  most_recent = true
}

module "queue" {
  source    = "./modules/queue"
  subnet_id = aws_subnet.private.id
}

module "dns" {
  source = "terraform-aws-modules/route53/aws"
}
