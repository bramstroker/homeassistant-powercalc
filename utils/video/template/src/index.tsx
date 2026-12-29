import {
  AbsoluteFill,
  Composition,
  Img,
  registerRoot,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";
import "@fontsource-variable/inter";
import { colors } from "./brand";
import { Tutorial, context, durationInFrames } from "./Tutorial";

function Progress() {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  return (
    <div
      style={{
        position: "absolute",
        bottom: 0,
        width: "100%",
        height: 8,
        background: colors.line,
      }}
    >
      <div
        style={{
          height: "100%",
          width: ((frame + 1) / durationInFrames) * 100 + "%",
          background: colors.accent,
        }}
      />
    </div>
  );
}

function Powercalc() {
  return (
    <AbsoluteFill
      style={{
        fontFamily: "Inter Variable, sans-serif",
        color: colors.text,
        background: `radial-gradient(circle at top left, ${colors.sun}3d, transparent 620px), linear-gradient(135deg,#f8fbfd,${colors.bg} 42%,#eaf0ff)`,
      }}
    >
      <Tutorial />
      <Img
        src={staticFile("powercalc-logo.svg")}
        alt="Powercalc"
        style={{ position: "absolute", left: 88, top: 60, width: 222 }}
      />
      <div
        style={{
          position: "absolute",
          left: 88,
          bottom: 69,
          fontSize: 24,
          fontWeight: 500,
          color: colors.muted,
        }}
      >
        {context}
      </div>
      <Progress />
    </AbsoluteFill>
  );
}

function Root() {
  return (
    <Composition
      id="Powercalc"
      component={Powercalc}
      durationInFrames={durationInFrames}
      fps={30}
      width={1920}
      height={1080}
    />
  );
}
registerRoot(Root);
