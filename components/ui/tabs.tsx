'use client';

import * as React from 'react';
import { cn } from '@/lib/utils';

export interface TabItem {
  id: string;
  label: string;
  disabled?: boolean;
}

export interface TabsProps {
  items: TabItem[];
  value: string;
  onChange: (value: string) => void;
  ariaLabel?: string;
  className?: string;
}

export function Tabs({
  items,
  value,
  onChange,
  ariaLabel = 'Tabs',
  className,
}: TabsProps) {
  const tabRefs = React.useRef<Array<HTMLButtonElement | null>>([]);

  function focusAndSelect(index: number) {
    onChange(items[index].id);
    tabRefs.current[index]?.focus();
  }

  function handleKeyDown(event: React.KeyboardEvent<HTMLButtonElement>, index: number) {
    const enabledIndices = items
      .map((item, i) => (item.disabled ? -1 : i))
      .filter((i) => i !== -1);
    const pos = enabledIndices.indexOf(index);
    if (pos === -1) return;

    if (event.key === 'ArrowRight') {
      event.preventDefault();
      focusAndSelect(enabledIndices[(pos + 1) % enabledIndices.length]);
    } else if (event.key === 'ArrowLeft') {
      event.preventDefault();
      focusAndSelect(
        enabledIndices[(pos - 1 + enabledIndices.length) % enabledIndices.length],
      );
    } else if (event.key === 'Home') {
      event.preventDefault();
      focusAndSelect(enabledIndices[0]);
    } else if (event.key === 'End') {
      event.preventDefault();
      focusAndSelect(enabledIndices[enabledIndices.length - 1]);
    }
  }

  return (
    <div
      role="tablist"
      aria-label={ariaLabel}
      className={cn(
        'flex items-center gap-1 overflow-x-auto border-b border-border-subtle',
        className,
      )}
    >
      {items.map((item, index) => {
        const isActive = item.id === value;
        return (
          <button
            key={item.id}
            ref={(el) => {
              tabRefs.current[index] = el;
            }}
            role="tab"
            type="button"
            aria-selected={isActive}
            disabled={item.disabled}
            tabIndex={isActive ? 0 : -1}
            onClick={() => onChange(item.id)}
            onKeyDown={(e) => handleKeyDown(e, index)}
            className={cn(
              'relative h-10 shrink-0 whitespace-nowrap px-3 text-sm font-medium',
              'transition-colors duration-150 ease-[var(--aptlyst-ease)]',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-sand',
              'disabled:cursor-not-allowed disabled:opacity-40',
              isActive ? 'text-ink' : 'text-ink-secondary hover:text-ink',
            )}
          >
            {item.label}
            {isActive && (
              <span
                className="absolute inset-x-0 bottom-0 h-[2px] bg-sand"
                aria-hidden="true"
              />
            )}
          </button>
        );
      })}
    </div>
  );
}
