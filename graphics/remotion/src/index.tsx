import React from "react";
import {AbsoluteFill, Composition, interpolate, registerRoot, useCurrentFrame, useVideoConfig} from "remotion";

type PulseProps = {
  accent: string;
};

const Pulse: React.FC<PulseProps> = ({accent}) => {
  const frame = useCurrentFrame();
  const {durationInFrames} = useVideoConfig();
  const progress = frame / Math.max(1, durationInFrames - 1);
  const pulse = 1 + Math.sin(frame / 5) * 0.035;
  const opacity = interpolate(
    frame,
    [0, 8, durationInFrames - 9, durationInFrames - 1],
    [0, 1, 1, 0],
    {extrapolateLeft: "clamp", extrapolateRight: "clamp"},
  );
  const ringRadius = interpolate(progress, [0, 1], [70, 600]);

  return (
    <AbsoluteFill
      style={{
        alignItems: "center",
        background:
          "radial-gradient(circle at 50% 50%, #28224a 0%, #111126 58%, #090914 100%)",
        justifyContent: "center",
        overflow: "hidden",
      }}
    >
      <svg width="1920" height="1080" viewBox="0 0 1920 1080">
        <circle
          cx="960"
          cy="540"
          r={ringRadius}
          fill="none"
          opacity={opacity * 0.38}
          stroke={accent}
          strokeWidth="5"
        />
        <circle
          cx="960"
          cy="540"
          r={210 * pulse}
          fill="none"
          opacity={opacity * 0.8}
          stroke={accent}
          strokeWidth="14"
        />
        <path
          d="M845 540h70l35-95 45 190 35-95h45"
          fill="none"
          opacity={opacity}
          stroke="#f8fbff"
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeWidth="22"
        />
      </svg>
    </AbsoluteFill>
  );
};

export const RemotionRoot: React.FC = () => (
  <>
    <Composition
      id="Pulse"
      component={Pulse}
      defaultProps={{accent: "#36d7ff"}}
      durationInFrames={90}
      fps={30}
      height={1080}
      width={1920}
    />
  </>
);

registerRoot(RemotionRoot);
