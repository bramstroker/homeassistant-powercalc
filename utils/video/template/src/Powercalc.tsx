import type { CSSProperties, ReactNode } from "react";
import {
  Easing,
  Interactive,
  interpolate,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";
import { colors } from "./brand";

export const ease = (frame: number, start: number, end: number) =>
  interpolate(frame, [start, end], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
    easing: Easing.bezier(0.32, 0, 0.14, 1),
  });

type StepProps = {
  label: string;
  title: string;
  detail: string;
  wide?: boolean;
  small?: boolean;
  first?: boolean;
  last?: boolean;
  style?: CSSProperties;
};

function StepText({
  label,
  title,
  detail,
  wide,
  small,
  first,
  last,
  style,
}: StepProps) {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  const enter = first ? 1 : ease(frame, 0, 10);
  const exit = last ? 0 : ease(frame, durationInFrames - 6, durationInFrames);
  return (
    <div
      style={{
        position: "absolute",
        left: 88,
        top: 538,
        width: wide ? 765 : 548,
        translate: "0 -50%",
        ...style,
      }}
    >
      <div
        style={{
          opacity: enter * (1 - exit),
          translate: `0 ${18 * (1 - enter)}px`,
        }}
      >
        <div
          style={{
            fontWeight: 780,
            fontSize: 26,
            letterSpacing: "0.08em",
            color: colors.accentDark,
            textTransform: "uppercase",
            marginBottom: 23,
            whiteSpace: "pre",
          }}
        >
          {label}
        </div>
        <div
          style={{
            whiteSpace: "pre-line",
            fontSize: small ? 65 : wide ? 96 : 81,
            letterSpacing: "-.036em",
            fontWeight: 730,
            lineHeight: 1.04,
            textWrap: "balance",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {title}
        </div>
        <div
          style={{
            maxWidth: wide ? 741 : 540,
            marginTop: 30,
            fontSize: wide ? 41 : 35,
            fontWeight: 450,
            color: colors.muted,
            letterSpacing: "-.014em",
            lineHeight: 1.38,
            textWrap: "pretty",
          }}
        >
          {detail}
        </div>
      </div>
    </div>
  );
}

export const Step = Interactive.create({
  Component: StepText,
  layout: "none",
  schema: {
    label: { type: "string", default: "", description: "Section" },
    title: { type: "string", default: "", description: "Heading" },
    detail: { type: "string", default: "", description: "Instructions" },
    wide: {
      type: "boolean",
      default: false,
      description: "Use with a portrait capture",
    },
    small: { type: "boolean", default: false, description: "Compact heading" },
    first: {
      type: "boolean",
      default: false,
      description: "Start fully visible",
    },
    last: {
      type: "boolean",
      default: false,
      description: "Hold through final frame",
    },
  },
});

export function ScreenFrame({
  portrait,
  children,
}: {
  portrait?: boolean;
  children: ReactNode;
}) {
  const frame = useCurrentFrame();
  const { height } = useVideoConfig();
  const h = portrait ? 924 : 772;
  return (
    <div
      style={{
        position: "absolute",
        left: portrait ? 951 : 688,
        top: (height - h) / 2,
        width: portrait ? 821 : 1160,
        height: h,
        overflow: "hidden",
        borderRadius: 18,
        background: colors.panel,
        boxShadow: `0 0 0 2px ${colors.line},0 22px 60px rgba(20,36,52,.14)`,
        translate: `0 ${(1 - ease(frame, 0, 11)) * 14}px`,
      }}
    >
      {children}
    </div>
  );
}

export function Mark({
  x,
  y,
  w,
  h,
  opacity = 1,
}: {
  x: number;
  y: number;
  w: number;
  h: number;
  opacity?: number;
}) {
  return (
    <div
      style={{
        position: "absolute",
        left: x,
        top: y,
        width: w,
        height: h,
        borderRadius: 8,
        opacity,
        backgroundColor: colors.accent + "16",
        boxShadow: `inset 0 0 0 2.4px ${colors.accentDark}`,
      }}
    />
  );
}

export const noteStyle: CSSProperties = {
  position: "absolute",
  left: 88,
  top: 811,
  width: 705,
  fontSize: 27,
  lineHeight: 1.38,
  color: colors.muted,
  borderLeft: `5px solid ${colors.accent}`,
  paddingLeft: 20,
};
