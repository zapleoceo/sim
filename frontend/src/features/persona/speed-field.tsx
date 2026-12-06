import { Field } from '@/components/field';
import { VOICE_SPEED, formatSpeed, normalizeSpeed } from './voice-picker-logic';

export interface SpeedFieldProps {
  id: string;
  label: string;
  hint: string;
  value: number;
  error?: string;
  onChange: (value: number) => void;
}

/** A speech-speed slider 0.8–1.5 with its value «×1.30»: voice notes and calls each have one. */
export function SpeedField({ id, label, hint, value, error, onChange }: SpeedFieldProps) {
  return (
    <Field id={id} label={label} hint={hint} error={error}>
      <div className="flex h-9 items-center gap-3">
        <input
          id={id}
          type="range"
          min={VOICE_SPEED.min}
          max={VOICE_SPEED.max}
          step={VOICE_SPEED.step}
          value={value}
          onChange={(e) => onChange(normalizeSpeed(Number(e.target.value)))}
          aria-valuetext={formatSpeed(value)}
          className="min-w-0 flex-1 accent-primary"
        />
        <output htmlFor={id} className="w-12 text-right text-sm font-medium tabular">
          {formatSpeed(value)}
        </output>
      </div>
    </Field>
  );
}
