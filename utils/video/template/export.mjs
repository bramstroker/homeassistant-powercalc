import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync } from "node:fs";

mkdirSync("out", { recursive: true });
function run(command, args) {
  execFileSync(command, args, { stdio: "inherit" });
}
const chapters = existsSync("chapters.txt")
  ? ["-i", "chapters.txt", "-map_metadata", "1", "-map_chapters", "1"]
  : [];
run("remotion", [
  "render",
  "Powercalc",
  "out/render.mp4",
  "--concurrency=4",
  "--crf=16",
  "--audio-bitrate=192k",
  "--overwrite",
]);
run("ffmpeg", [
  "-v",
  "error",
  "-y",
  "-i",
  "out/render.mp4",
  ...chapters,
  "-map",
  "0:v:0",
  "-map",
  "0:a?",
  "-c",
  "copy",
  "-movflags",
  "+faststart",
  "out/tutorial.mp4",
]);
run("ffmpeg", [
  "-v",
  "error",
  "-y",
  "-i",
  "out/tutorial.mp4",
  "-frames:v",
  "1",
  "-vf",
  "scale=1280:-2",
  "-q:v",
  "2",
  "out/poster.jpg",
]);
