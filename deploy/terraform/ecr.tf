# One image, two services. Same repo, pushed once, run as both api and worker via
# different container commands (see ecs.tf). A second repo is unnecessary.
resource "aws_ecr_repository" "app" {
  name                 = local.name
  image_tag_mutability = "MUTABLE"
  force_delete         = true # demo convenience; remove for prod

  image_scanning_configuration {
    scan_on_push = true
  }
}

# Keep only the most recent images so the repo does not grow unbounded.
resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "keep last 10 images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 10
      }
      action = { type = "expire" }
    }]
  })
}
