import { describe, it, expect } from 'vitest';
import { useState } from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { FindingsSection, withKeys, type ScanFinding } from '@/components/shared/SecurityFindings';
import type { SecurityScanFinding } from '@/api/client';

const finding: SecurityScanFinding = {
  tool: 'checkov', type: 'MISCONFIG', rule_id: 'CKV_AZURE_165',
  severity: 'MEDIUM',
  title: 'Ensure the registry uses a current TLS version',
  message: 'Ensure the registry uses a current TLS version',
  file: 'main.tf', line: 10, resource: 'azurerm_container_registry.acr',
  version: '', fixed_version: '', code: 'resource "azurerm_container_registry" "acr" {}',
  guideline: 'https://docs.example.com/azr-165',
  fixable: true, fix_type: 'configuration_change', fix_difficulty: 'easy',
  requires_human_intervention: false, fix_guidance: 'https://docs.example.com/azr-165',
};

// Controlled wrapper so a card can be expanded by clicking its header.
const Harness: React.FC<{ findings: SecurityScanFinding[] }> = ({ findings }) => {
  const [expandedId, setExpandedId] = useState<string | null>(null);
  return (
    <FindingsSection
      title="Fixable" kind="fixable"
      findings={withKeys(findings) as ScanFinding[]}
      expandedId={expandedId} setExpandedId={setExpandedId}
    />
  );
};

describe('SecurityFindings — checkov detail rendering', () => {
  it('shows the description and the file:line location (not just the rule id)', () => {
    render(<Harness findings={[finding]} />);
    expect(screen.getByText(finding.title)).toBeInTheDocument();
    expect(screen.getByText(/main\.tf:10/)).toBeInTheDocument();
  });

  it('renders a clickable remediation link when the guideline is a URL', async () => {
    const user = userEvent.setup();
    render(<Harness findings={[finding]} />);
    // The remediation link lives in the expandable body — open the card.
    await user.click(screen.getByText(finding.title));
    const link = await screen.findByRole('link', { name: /remediation guide/i });
    expect(link).toHaveAttribute('href', 'https://docs.example.com/azr-165');
  });
});
