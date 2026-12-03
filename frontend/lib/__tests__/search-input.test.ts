import React, { Children, isValidElement } from "react";
import type { JSX, KeyboardEvent, ReactElement, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SearchInput } from "@/components/search-input";
import type { SearchInputProps } from "@/components/search-input";
import { MAX_ANALYSIS_INPUT_CHARACTERS } from "@/lib/request-limits";

function findControl<Tag extends "textarea" | "button">(
  node: ReactNode,
  tag: Tag,
): ReactElement<JSX.IntrinsicElements[Tag]> | undefined {
  for (const child of Children.toArray(node)) {
    if (!isValidElement<JSX.IntrinsicElements[Tag]>(child)) continue;
    if (child.type === tag) return child;
    const match = findControl(child.props.children, tag);
    if (match) return match;
  }
}

function renderInput(overrides: Partial<SearchInputProps> = {}) {
  const onSubmit = vi.fn();
  const view = SearchInput({
    inputValue: "合成核查输入",
    onInputChange: vi.fn(),
    onSubmit,
    mode: "fast",
    onModeChange: vi.fn(),
    models: [],
    selectedModel: "",
    defaultModel: "",
    onModelChange: vi.fn(),
    isStreaming: false,
    demoCases: [],
    isDemoInput: false,
    onSelectExample: vi.fn(),
    backendState: "online",
    searchSources: [],
    activeSources: [],
    onToggleSource: vi.fn(),
    ...overrides,
  });
  const textarea = findControl(view, "textarea");
  const button = findControl(view, "button");
  if (!textarea?.props.onKeyDown || !button) throw new Error("Missing search controls");
  const onKeyDown = textarea.props.onKeyDown;

  return {
    onSubmit,
    button: button.props,
    pressEnter({ isComposing = false, keyCode = 13, shiftKey = false } = {}) {
      const preventDefault = vi.fn();
      onKeyDown({
        key: "Enter",
        shiftKey,
        nativeEvent: { isComposing, keyCode },
        preventDefault,
      } as unknown as KeyboardEvent<HTMLTextAreaElement>);
      return preventDefault;
    },
  };
}

beforeEach(() => { vi.stubGlobal("React", React); });
afterEach(() => { vi.unstubAllGlobals(); });

describe("search input submission", () => {
  it.each([
    ["native composition", { isComposing: true, keyCode: 13 }],
    ["Safari's IME key code", { isComposing: false, keyCode: 229 }],
  ] as const)("leaves candidate confirmation alone during %s and submits the next Enter", (_, event) => {
    const { onSubmit, pressEnter } = renderInput();

    expect(pressEnter(event)).not.toHaveBeenCalled();
    expect(onSubmit).not.toHaveBeenCalled();

    expect(pressEnter()).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("preserves Shift+Enter for a newline", () => {
    const { onSubmit, pressEnter } = renderInput();

    expect(pressEnter({ shiftKey: true })).not.toHaveBeenCalled();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("keeps the submit button connected to the submit callback", () => {
    const { button, onSubmit } = renderInput();

    expect(button.disabled).toBe(false);
    expect(button.onClick).toBe(onSubmit);
  });

  it.each([
    ["blank input", { inputValue: "   " }],
    ["an active run", { isStreaming: true }],
  ] as const)("disables the submit button for %s", (_, props) => {
    expect(renderInput(props).button.disabled).toBe(true);
  });

  it("blocks keyboard and button submission for oversized input", () => {
    const { button, onSubmit, pressEnter } = renderInput({
      inputValue: "字".repeat(MAX_ANALYSIS_INPUT_CHARACTERS + 1),
    });

    expect(button.disabled).toBe(true);
    expect(pressEnter()).toHaveBeenCalledTimes(1);
    expect(onSubmit).not.toHaveBeenCalled();
  });
});
