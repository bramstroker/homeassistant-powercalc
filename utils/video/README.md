# Powercalc tutorial videos

Start in the repository root with Node.js 22, npm and FFmpeg on your path.
Choose a new folder name for each tutorial. Existing projects are preserved.

```sh
node utils/video/create.mjs energy-groups-en
cd work/energy-groups-en
npm install
npm run dev
```

## Tell the story

Edit `src/Tutorial.tsx`. Set the footer context, duration in frames and
instructions. The composition runs at 30 fps in 1920 × 1080.

- Use one `Step` per action. Set `first` on the opening step so frame zero
  works as the poster. Set `last` on the closing step so it stays legible.
- Put recordings in `public/` and show them inside `ScreenFrame`. Pair
  `portrait` on the frame with `wide` on the step for a narrow device page.
  Keep the original Home Assistant colors. Use `Mark` to highlight a control.
- Include the Home Assistant version and identify simulated examples.
  Check for private data, clipped text and unreadable controls at embed size.

## Check and export

`npm run check` verifies the design snapshot and runs TypeScript.
`npm run export` runs those checks before rendering `out/tutorial.mp4`
and `out/poster.jpg`. Optionally add an FFmpeg metadata file named
`chapters.txt` in the project root for chapter navigation.

The generator takes the SVG from `website/assets/powercalc-logo.svg` and
the palette from `website/index.html`. Each project keeps a snapshot of
both plus the shared composition and layout. The check catches edits to
these files, missing shared components and common inline color or font
overrides in `Tutorial.tsx`. Review the rendered frames as well. A direct
Remotion render bypasses the project checks.

For intentional design changes, update the website assets or the shared
template. Generate a fresh project and transfer the tutorial content and
recordings. This keeps archived projects reproducible.

## Documentation

Host the MP4 and poster at versioned URLs outside the integration package.
Keep the written steps on the documentation page, include the version
shown and provide captions for speech. Let the reader start playback.

```html
<video controls playsinline preload="none" poster="poster.jpg"
       width="1280" height="720" style="max-width:100%;height:auto">
  <source src="tutorial.mp4" type="video/mp4">
  <a href="tutorial.mp4">Download the tutorial</a>
</video>
```
