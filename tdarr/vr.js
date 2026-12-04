"use strict";

// A deliberately conservative queue filter, not proof of VR projection.
module.exports = async (args) => {
  const video = args.inputFileObj.ffProbeData?.streams?.find(stream => stream.codec_type === "video");
  const width = Number(video?.width);
  const height = Number(video?.height);
  let outputNumber = 1;
  let reason = "regular video";
  if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    outputNumber = 3;
    reason = "missing video dimensions; review required";
  } else if (Math.max(width, height) < 1920 || Math.min(width, height) < 1080) {
    reason = "below Full HD; VR ratio check skipped";
  } else if (Math.abs(width / height - 2) / 2 <= 0.02) {
    outputNumber = 2;
    reason = "Full HD+ 2:1 VR candidate";
  }
  args.jobLog?.(`VR filter: ${width}x${height}; ${reason}; output=${outputNumber}`);
  return {outputFileObj: args.inputFileObj, outputNumber, variables: args.variables};
};
