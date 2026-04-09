.PHONY: help deploy destroy plan status terraform-clean

help:
	@echo "Nephelix Infrastructure Commands"
	@echo ""
	@echo "Deployment:"
	@echo "  make deploy          - Deploy infrastructure (with confirmation)"
	@echo "  make deploy-auto     - Deploy infrastructure (skip confirmation)"
	@echo ""
	@echo "Cleanup:"
	@echo "  make destroy         - Destroy all resources (with confirmation)"
	@echo "  make destroy-auto    - Destroy all resources (skip confirmation)"
	@echo ""
	@echo "Planning:"
	@echo "  make plan            - Show Terraform deployment plan"
	@echo "  make status          - Show current infrastructure state"
	@echo "  make terraform-clean - Remove Terraform state files"

deploy:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action deploy

deploy-auto:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action deploy -Auto

destroy:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action destroy

destroy-auto:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action destroy -Auto

plan:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action plan

status:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action status

terraform-clean:
	@rm -r infrastructure/terraform/.terraform 2>/dev/null || true
	@rm infrastructure/terraform/.terraform.lock.hcl 2>/dev/null || true
	@rm infrastructure/terraform/tfplan 2>/dev/null || true
	@echo "Terraform state cleaned"
	
# ACR Management
acr-create:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action acr-create

acr-destroy:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action acr-destroy

# Optional auto version (no confirmation)
acr-destroy-auto:
	@powershell -File scripts/deploy_and_cleanup.ps1 -Action acr-destroy -Auto