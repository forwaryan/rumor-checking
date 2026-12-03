"use client";

import type { DemoCaseSummary } from "@/types/report";
import type { SearchSource } from "@/lib/api-client";
import { analysisInputError, MAX_ANALYSIS_INPUT_CHARACTERS } from "@/lib/request-limits";

export interface SearchInputProps {
  inputValue: string;
  onInputChange: (value: string) => void;
  onSubmit: () => void;
  mode: "fast" | "deep";
  onModeChange: (mode: "fast" | "deep") => void;
  models: string[];
  selectedModel: string;
  defaultModel: string;
  onModelChange: (model: string) => void;
  isStreaming: boolean;
  demoCases: DemoCaseSummary[];
  isDemoInput: boolean;
  onSelectExample: (demo: DemoCaseSummary) => void;
  backendState: "checking" | "online" | "offline" | "degraded";
  searchSources: SearchSource[];
  activeSources: string[];
  onToggleSource: (sourceId: string) => void;
}

export function SearchInput({
  inputValue,
  onInputChange,
  onSubmit,
  mode,
  onModeChange,
  models,
  selectedModel,
  defaultModel,
  onModelChange,
  isStreaming,
  demoCases,
  isDemoInput,
  onSelectExample,
  backendState,
  searchSources,
  activeSources,
  onToggleSource,
}: SearchInputProps) {
  const enabledSources = searchSources.filter((s) => s.enabled);
  const inputError = analysisInputError(inputValue);

  return (
    <main className="app app--idle">
      <div className="search-page">
        <header className="search-page__brand">
          <div className="brand-lockup">
            <span className="brand-mark" aria-hidden="true">
              <svg viewBox="0 0 24 24" role="img">
                <path d="M12 2.5 20 6v5.8c0 4.8-3.2 8.2-8 9.7-4.8-1.5-8-4.9-8-9.7V6l8-3.5Z" />
                <path d="m8.4 12 2.2 2.2 5-5" />
              </svg>
            </span>
            <span className="brand-name">较真</span>
          </div>
          <div className="search-page__eyebrow">谣言核查 · 帮你判断真假</div>
          <h1>别急着相信，<br /><span>先把证据找齐。</span></h1>
          <p>输入传闻、新闻标题或链接。我们会拆解事实、交叉检索，并说明结论来自哪里。</p>
        </header>

        <div className="search-panel">
          <label className="search-panel__label" htmlFor="claim-input">你想核查什么？</label>
          {isDemoInput && <p>演示输入示例：示例内容不代表真实事件；提交后将按当前检索范围核查。</p>}
          <div className="search-box">
            <textarea
              id="claim-input"
              className="search-box__input"
              rows={3}
              placeholder="例如：网传某地将实行新的公共交通政策，这是真的吗？"
              value={inputValue}
              aria-invalid={Boolean(inputError)}
              aria-describedby="claim-input-limit"
              onChange={(e) => onInputChange(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  // Safari can report IME confirmation with keyCode 229 and isComposing false.
                  if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
                  e.preventDefault();
                  if (!inputError) onSubmit();
                }
              }}
            />
            <button
              className="search-box__submit"
              onClick={onSubmit}
              disabled={isStreaming || !inputValue.trim() || Boolean(inputError)}
            >
              <span>{isStreaming ? "核查中" : "开始核查"}</span>
              <svg viewBox="0 0 20 20" aria-hidden="true"><path d="m7 4 6 6-6 6" /></svg>
            </button>
          </div>

          <p id="claim-input-limit" role={inputError ? "alert" : undefined}>
            {inputError ?? `输入最多 ${MAX_ANALYSIS_INPUT_CHARACTERS.toLocaleString("zh-CN")} 个字符；超出后请缩短内容再核查。`}
          </p>

          <fieldset className="search-mode">
            <legend className="search-mode__label">核查方式</legend>
            <div className="search-mode__options">
              <label className={`search-mode__option${mode === "deep" ? " search-mode__option--selected" : ""}`}>
                <input type="radio" name="analysis-mode" value="deep" checked={mode === "deep"} onChange={() => onModeChange("deep")} disabled={isStreaming} />
                <span><strong>大模型深度核查</strong><small>多轮检索、逐条判定，可能需要几分钟</small></span>
              </label>
              <label className={`search-mode__option${mode === "fast" ? " search-mode__option--selected" : ""}`}>
                <input type="radio" name="analysis-mode" value="fast" checked={mode === "fast"} onChange={() => onModeChange("fast")} disabled={isStreaming} />
                <span><strong>普通核查</strong><small>快速检索并给出初步结果</small></span>
              </label>
            </div>
          </fieldset>

          <details className="search-advanced">
            <summary>
              高级设置 · {mode === "deep" ? "分析模型与检索范围" : "检索范围"}
            </summary>
            {mode === "deep" && (
              <div className="search-mode__model">
                <label htmlFor="analysis-model">分析模型</label>
                <select id="analysis-model" value={selectedModel} onChange={(e) => onModelChange(e.target.value)} disabled={isStreaming || models.length === 0}>
                  <option value="">自动选择{defaultModel ? `（首选 ${defaultModel}，可切换）` : "（可切换）"}</option>
                  {models.map((model) => <option key={model} value={model}>{model}（固定）</option>)}
                </select>
              </div>
            )}
            {enabledSources.length > 0 && (
              <fieldset className="search-sources">
                <legend className="search-sources__label">检索范围</legend>
                <div className="search-sources__options">
                  {enabledSources.map((source) => {
                    const checked = activeSources.includes(source.id);
                    const isLastActive = checked && activeSources.length <= 1;
                    return (
                      <label
                        key={source.id}
                        className="search-sources__item"
                        title={isLastActive ? "至少保留一个搜索源" : source.description}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => onToggleSource(source.id)}
                          disabled={isStreaming || isLastActive}
                        />
                        <span className="search-sources__name">{source.label}</span>
                      </label>
                    );
                  })}
                </div>
              </fieldset>
            )}
          </details>

          <div className="examples-block">
            <span className="examples-block__label">演示输入 · 点击后填入输入框</span>
            <div className="examples">
              {demoCases.slice(0, 4).map((demo) => (
                <button key={demo.id} className="examples__chip" onClick={() => onSelectExample(demo)}>
                  {demo.title}
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="trust-strip" aria-label="核查原则">
          <span><strong>01</strong> 多源交叉验证</span>
          <span><strong>02</strong> 证据逐条可追溯</span>
          <span><strong>03</strong> 不确定就明确说</span>
        </div>

        <div className="search-page__status" role="status">
          <span className={`status-dot status-dot--${backendState}`} />
          <span>{backendState === "online" ? "服务正常" : backendState === "offline" ? "服务离线" : backendState === "degraded" ? "服务降级" : "检测中..."}</span>
        </div>
      </div>
    </main>
  );
}
