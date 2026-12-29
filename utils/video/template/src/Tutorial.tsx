import { Track } from "remotion";
import { Step, ScreenFrame } from "./Powercalc";
import { colors } from "./brand";

export const context = "Home Assistant";
export const durationInFrames = 180;

export function Tutorial() {
  return (
    <>
      <ScreenFrame>
        <div
          style={{
            display: "grid",
            placeItems: "center",
            height: "100%",
            fontSize: 42,
            color: colors.muted,
          }}
        >
          Your Home Assistant capture
        </div>
      </ScreenFrame>
      <Track name="Instructions">
        <Step
          name="Opening"
          from={0}
          durationInFrames={180}
          first
          last
          label="01   /   Setup"
          title="Powercalc"
          detail="Show one action at a time."
        />
      </Track>
    </>
  );
}
