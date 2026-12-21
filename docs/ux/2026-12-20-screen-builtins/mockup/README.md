# Drawing the mockups again

The pictures in `../800x480` and `../1024x600` are drawn by the screen firmware's own UI code
(TaskTask/homespeak-hardware at `fbf707f`), built for the desktop by its render tool (`tools/render/README.md`
there). `mockups.cpp` draws the proposed views with the firmware's helpers and theme on LVGL's top layer, over the
pages `scenes.txt` puts up (the home page, the firmware's real doorbell page and recipe overlay). It is a mockup,
not firmware code.

In a homespeak-hardware checkout:

1. Copy `tools/render` to `tools/mockup`, put `mockups.cpp`, `mockups.h` and `scenes.txt` in it, and apply
   `render_main.diff` to `tools/mockup/render_main.cpp` (an `@mock <scene>` line that calls `mock_scene`).
2. Add two envs to `platformio.ini`:

   ```ini
   [env:mockup-sunton]
   extends = env:native-render-sunton
   build_src_filter = +<core/> +<ui/> +<../tools/mockup/>

   [env:mockup-7b]
   extends = env:native-render-7b
   build_src_filter = +<core/> +<ui/> +<../tools/mockup/>
   ```
3. Build and draw (from the checkout's root, so `test/fixtures/doorbell.jpg` is found), then convert to PNG:

   ```sh
   pio run -e mockup-sunton && .pio/build/mockup-sunton/program tools/mockup/scenes.txt out/800x480
   pio run -e mockup-7b && .pio/build/mockup-7b/program tools/mockup/scenes.txt out/1024x600
   python3 -c "from PIL import Image; import glob, os
   for f in glob.glob('out/*/*.ppm'): Image.open(f).save(f[:-4] + '.png', optimize=True); os.remove(f)"
   ```

The render's lint reports the page under each full-screen view as covered; that is expected here.
