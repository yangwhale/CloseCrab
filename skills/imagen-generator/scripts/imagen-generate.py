#!/usr/bin/env python3
"""Gemini Image — Text-to-image and image-to-image generation via Google GenAI SDK (Vertex AI).

Gateway mode: when GOOGLE_GEMINI_BASE_URL is set (a Gemini-API-compatible proxy such as
LiteLLM), the client uses api-key mode with GEMINI_API_KEY and the SDK sends requests to that
base URL; no GCP project / ADC is needed. Unset = Vertex as before.
"""

import argparse
import base64
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path


MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def make_client():
    from google import genai

    if os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip():
        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            print("Error: GOOGLE_GEMINI_BASE_URL is set but GEMINI_API_KEY is empty", file=sys.stderr)
            sys.exit(1)
        return genai.Client(api_key=api_key, vertexai=False)
    return genai.Client(vertexai=True, project=get_project(), location="global")


def get_project():
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        try:
            project = subprocess.check_output(
                ["gcloud", "config", "get-value", "project"],
                stderr=subprocess.DEVNULL, text=True
            ).strip()
        except Exception:
            pass
    if not project:
        print("Error: No GCP project. Set GOOGLE_CLOUD_PROJECT or run 'gcloud config set project <id>'", file=sys.stderr)
        sys.exit(1)
    return project


def _load_reference_parts(image_paths, types):
    """Load reference images as types.Part objects in caller-specified order.

    Reference images are prepended to the prompt — model treats them as
    the visual baseline to edit/preserve. Order matters: first image is
    the primary baseline, subsequent ones are additional context.
    """
    parts = []
    for raw in image_paths:
        p = Path(raw).expanduser()
        if not p.is_file():
            print(f"Error: reference image not found: {p}", file=sys.stderr)
            sys.exit(1)
        mime = MIME_BY_EXT.get(p.suffix.lower())
        if not mime:
            print(f"Error: unsupported image extension {p.suffix} (need {sorted(MIME_BY_EXT)})", file=sys.stderr)
            sys.exit(1)
        data = p.read_bytes()
        parts.append(types.Part.from_bytes(data=data, mime_type=mime))
        print(f"Reference image: {p.name} ({len(data)/1024:.0f} KB, {mime})", file=sys.stderr)
    return parts


def generate_image(prompt, model, aspect, resolution, image_paths=None):
    from google import genai
    from google.genai import types

    client = make_client()

    contents = []
    if image_paths:
        contents.extend(_load_reference_parts(image_paths, types))
    contents.append(prompt)

    response = client.models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(
            response_modalities=["TEXT", "IMAGE"],
            image_config=types.ImageConfig(
                aspect_ratio=aspect,
                image_size=resolution,
            ),
        ),
    )

    # Extract image data from response
    for part in response.candidates[0].content.parts:
        if part.inline_data and part.inline_data.data:
            return part.inline_data.data

    # No image found — dump text parts for debugging
    for part in response.candidates[0].content.parts:
        if hasattr(part, "text") and part.text:
            print(f"Model text: {part.text[:200]}", file=sys.stderr)
    print("Error: No image in response", file=sys.stderr)
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Generate images with Gemini on Vertex AI")
    parser.add_argument("prompt", help="Text prompt for image generation")
    parser.add_argument("--aspect", default="1:1",
                        help="Aspect ratio (default: 1:1)")
    parser.add_argument("--count", type=int, default=1,
                        help="Number of images to generate, 1-4 (default: 1)")
    parser.add_argument("--resolution", default="1K",
                        help="Output resolution: 1K (default), 2K, 4K")
    parser.add_argument("--output", dest="output_name", default="",
                        help="Custom output filename (without extension)")
    parser.add_argument("--model", default="gemini-3-pro-image",
                        help="Model ID (default: gemini-3-pro-image)")
    parser.add_argument("--image", dest="image_paths", action="append", default=[],
                        help="Reference image for image-to-image editing. Repeat for multiple refs (first = primary baseline).")
    args = parser.parse_args()

    web_root = os.environ.get("CC_PAGES_WEB_ROOT")
    url_prefix = os.environ.get("CC_PAGES_URL_PREFIX")
    if not web_root or not url_prefix:
        print("Error: Set CC_PAGES_WEB_ROOT and CC_PAGES_URL_PREFIX env vars", file=sys.stderr)
        sys.exit(1)

    output_dir = os.path.join(web_root, "assets", "imagen")
    base_url = f"{url_prefix}/assets/imagen"
    os.makedirs(output_dir, exist_ok=True)

    # Generate output name if not specified
    output_name = args.output_name
    if not output_name:
        sanitized = re.sub(r"[^a-zA-Z0-9]+", "-", args.prompt)[:30].rstrip("-")
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        output_name = f"{sanitized}-{timestamp}"

    for i in range(1, args.count + 1):
        img_bytes = generate_image(args.prompt, args.model, args.aspect, args.resolution, args.image_paths)

        suffix = f"-{i}" if args.count > 1 else ""
        filename = f"{output_name}{suffix}.png"
        filepath = os.path.join(output_dir, filename)

        import tempfile
        tmp_path = os.path.join(tempfile.gettempdir(), filename)
        with open(tmp_path, "wb") as f:
            f.write(img_bytes)

        # Upload via gcloud to ensure correct Content-Type and bypass gcsfuse delay
        bucket = os.environ.get("GCS_BUCKET", "").strip().removeprefix("gs://").rstrip("/")
        if not bucket:
            print("Warning: GCS_BUCKET is not set; writing to the local mount only", file=sys.stderr)
        else:
            gcs_dest = f"gs://{bucket}/cc-pages/assets/imagen/{filename}"
            try:
                subprocess.run([
                    "gcloud", "storage", "cp", tmp_path, gcs_dest,
                    "--content-type=image/png"
                ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except subprocess.CalledProcessError as e:
                print(f"Warning: Failed to upload to GCS: {e}", file=sys.stderr)
        # Local gcsfuse mount: keeps it in sync locally, or is the fallback
        with open(filepath, "wb") as f:
            f.write(img_bytes)

        url = f"{base_url}/{filename}"
        print(url)


if __name__ == "__main__":
    main()
