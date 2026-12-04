"use strict";

// The first stream can be audio (for example in older WMV containers).
module.exports = async (args) => {
  const streams = args.inputFileObj.ffProbeData?.streams || [];
  const videoIndex = streams.findIndex(stream => stream.codec_type === "video" && !Number(stream.disposition?.attached_pic));
  const hasAudio = streams.some(stream => stream.codec_type === "audio");
  const medium = videoIndex >= 0 ? "video" : hasAudio ? "audio" : "other";
  const outputFileObj = {...args.inputFileObj, fileMedium: medium};
  if (videoIndex >= 0) {
    outputFileObj.videoStreamIndex = videoIndex;
    outputFileObj.video_codec_name = streams[videoIndex].codec_name;
  }
  args.jobLog?.(`Media filter: ${medium}; video stream index=${videoIndex}`);
  return {outputFileObj, outputNumber: videoIndex >= 0 ? 1 : hasAudio ? 2 : 3, variables: args.variables};
};
