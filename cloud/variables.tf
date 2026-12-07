variable "aws_region" {
  description = "AWS region for the demo workflow"
  type        = string
  default     = "us-east-1"
}

variable "project_prefix" {
  description = "Prefix applied to demo resource names"
  type        = string
  default     = "revalio-takeoff-demo"
}
