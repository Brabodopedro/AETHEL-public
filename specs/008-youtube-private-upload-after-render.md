# SPEC 008 — YouTube Private Upload After Render

## 1. Context

The AETHEL project is an AI/video pipeline that processes uploaded videos through multiple phases:

1. video upload
2. analysis
3. planning
4. rendering
5. output storage
6. output review/publication

The current render phase generates a final video output and stores its artifact metadata. The next required capability is to automatically upload the rendered video to YouTube as a **private video** after the render completes successfully.

This feature must not publish the video publicly. The first upload must always be private.

---

## 2. Goal

Add automatic YouTube private upload after a successful render.

After the render worker finishes producing the final video file, the system should:

1. detect the successful render output;
2. upload the final rendered video to YouTube;
3. create or update YouTube-related metadata in the database;
4. expose YouTube upload information through the API;
5. preserve the current render and storage flow;
6. avoid breaking existing outputs, videos, and render artifacts.

---

## 3. Non-Goals

This SPEC does not include:

- public publishing to YouTube;
- TikTok upload;
- Instagram/Reels upload;
- scheduling publication;
- OAuth web UI flow;
- frontend implementation;
- Dockerfile changes unless strictly required;
- migration edits unless schema changes are explicitly required;
- refactoring the entire pipeline;
- changing existing render behavior;
- changing existing storage behavior;
- uploading failed renders;
- deleting local or stored render artifacts after upload.

---

## 4. Primary Files to Inspect First

Start by inspecting only these files:

```text
apps/api/aethel_api/outputs_api.py
apps/api/aethel_api/videos_api.py
apps/workers/aethel_workers/rendering.py
apps/workers/aethel_workers/worker.py
packages/shared/aethel_shared/models.py
```
