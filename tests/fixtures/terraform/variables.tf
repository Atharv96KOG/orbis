variable "instance_type" {
  type    = string
  default = "t3.micro"
}

output "vpc_id" {
  value = aws_vpc.main.id
}
