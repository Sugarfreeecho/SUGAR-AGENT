import React from 'react';

type State = { error: Error | null; copied: boolean };

export class ErrorBoundary extends React.Component<{ children: React.ReactNode }, State> {
  state: State = { error: null, copied: false };

  static getDerivedStateFromError(error: Error): State {
    return { error, copied: false };
  }

  private copyError = async () => {
    const err = this.state.error;
    if (!err) return;
    try {
      await navigator.clipboard.writeText(`${err.name}: ${err.message}\n${err.stack || ''}`);
      this.setState({ copied: true });
    } catch {
      this.setState({ copied: false });
    }
  };

  render() {
    if (!this.state.error) return this.props.children;
    return (
      <main className="app error-boundary" role="alert">
        <h1>侧栏渲染遇到异常</h1>
        <p className="secondary">会话数据未丢失，可尝试重新加载侧栏或复制错误信息用于排查。</p>
        <pre>{this.state.error.message || String(this.state.error)}</pre>
        <div className="error-boundary-actions">
          <button className="primary" type="button" onClick={() => this.setState({ error: null, copied: false })}>
            重试渲染
          </button>
          <button type="button" onClick={() => location.reload()}>
            重新加载侧栏
          </button>
          <button type="button" onClick={() => void this.copyError()}>
            {this.state.copied ? '已复制错误' : '复制错误信息'}
          </button>
        </div>
      </main>
    );
  }
}
