import React, { useState } from 'react';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { oneLight } from 'react-syntax-highlighter/dist/esm/styles/prism';
import { Copy, Check, Download } from 'lucide-react';

interface CodeBlockProps {
  code: string;
  language?: string;
  fileName?: string;
  showLineNumbers?: boolean;
  maxHeight?: string;
}

export const CodeBlock: React.FC<CodeBlockProps> = ({
  code,
  language = 'rego',
  fileName,
  showLineNumbers = true,
  maxHeight = '500px',
}) => {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    await navigator.clipboard.writeText(code);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  const handleDownload = () => {
    const blob = new Blob([code], { type: 'text/plain' });
    const url  = URL.createObjectURL(blob);
    const a    = document.createElement('a');
    a.href     = url;
    a.download = fileName ?? `policy.${language === 'rego' ? 'rego' : language}`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const lines  = code.split('\n').length;
  const sizeKb = (new Blob([code]).size / 1024).toFixed(1);

  return (
    <div className="rounded-xl border border-gray-200 overflow-hidden shadow-sm">
      {/* Header bar — always shown */}
      <div className="flex items-center justify-between px-4 py-2.5 border-b border-gray-200 bg-gray-50">
        <div className="flex items-center gap-3">
          {fileName && <span className="text-sm font-semibold text-gray-900">{fileName}</span>}
          <span className="text-xs font-medium text-gray-500 uppercase">{language}</span>
          <span className="text-xs text-gray-400">{lines} lines</span>
          <span className="text-xs text-gray-400">{sizeKb} KB</span>
        </div>
        <div className="flex items-center gap-1">
          <button
            id="code-copy-btn"
            onClick={handleCopy}
            title="Copy to clipboard"
            className="p-1.5 rounded-md hover:bg-gray-200 transition-colors"
          >
            {copied
              ? <Check    className="w-4 h-4 text-success-600" />
              : <Copy     className="w-4 h-4 text-gray-500"    />}
          </button>
          <button
            id="code-download-btn"
            onClick={handleDownload}
            title="Download file"
            className="p-1.5 rounded-md hover:bg-gray-200 transition-colors"
          >
            <Download className="w-4 h-4 text-gray-500" />
          </button>
        </div>
      </div>

      {/* Light-mode syntax highlight */}
      <div style={{ maxHeight, overflow: 'auto' }}>
        <SyntaxHighlighter
          language={language}
          style={oneLight}
          showLineNumbers={showLineNumbers}
          customStyle={{ margin: 0, background: 'transparent', fontSize: '13px', lineHeight: '1.6' }}
        >
          {code}
        </SyntaxHighlighter>
      </div>
    </div>
  );
};

export default CodeBlock;
