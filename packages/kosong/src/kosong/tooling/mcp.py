import mcp.types

import kosong.message

# Base64 image subtypes the chat providers accept; anything else (e.g. SVG)
# makes them raise ChatProviderError later during request serialization.
SUPPORTED_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def _check_image_mime_type(mimeType: str) -> None:
    if mimeType not in SUPPORTED_IMAGE_MIME_TYPES:
        raise ValueError(f"Unsupported mime type: {mimeType}")


def convert_mcp_content(part: mcp.types.ContentBlock) -> kosong.message.ContentPart:
    """Convert MCP content block to kosong message content part.

    Raises:
        ValueError: If the content type or mime type is not supported.
    """
    match part:
        case mcp.types.TextContent(text=text):
            return kosong.message.TextPart(text=text)
        case mcp.types.ImageContent(data=data, mimeType=mimeType):
            _check_image_mime_type(mimeType)
            return kosong.message.ImageURLPart(
                image_url=kosong.message.ImageURLPart.ImageURL(url=f"data:{mimeType};base64,{data}")
            )

        case mcp.types.AudioContent(data=data, mimeType=mimeType):
            return kosong.message.AudioURLPart(
                audio_url=kosong.message.AudioURLPart.AudioURL(url=f"data:{mimeType};base64,{data}")
            )
        case mcp.types.EmbeddedResource(
            resource=mcp.types.BlobResourceContents(uri=_uri, mimeType=mimeType, blob=blob)
        ):
            mimeType = mimeType or "application/octet-stream"
            if mimeType.startswith("image/"):
                _check_image_mime_type(mimeType)
                return kosong.message.ImageURLPart(
                    type="image_url",
                    image_url=kosong.message.ImageURLPart.ImageURL(
                        url=f"data:{mimeType};base64,{blob}",
                    ),
                )
            elif mimeType.startswith("audio/"):
                return kosong.message.AudioURLPart(
                    type="audio_url",
                    audio_url=kosong.message.AudioURLPart.AudioURL(
                        url=f"data:{mimeType};base64,{blob}"
                    ),
                )
            elif mimeType.startswith("video/"):
                return kosong.message.VideoURLPart(
                    type="video_url",
                    video_url=kosong.message.VideoURLPart.VideoURL(
                        url=f"data:{mimeType};base64,{blob}"
                    ),
                )

            else:
                raise ValueError(f"Unsupported mime type: {mimeType}")
        case mcp.types.EmbeddedResource(resource=mcp.types.TextResourceContents(text=text)):
            return kosong.message.TextPart(text=text)
        case mcp.types.ResourceLink(uri=uri, mimeType=mimeType, description=_description):
            mimeType = mimeType or "application/octet-stream"
            # Only fetched URLs can be handed to the providers; a file:// or
            # custom-scheme link would fail later outside the ValueError fallback.
            if uri.scheme not in ("http", "https"):
                raise ValueError(f"Unsupported resource link URI scheme: {uri}")
            if mimeType.startswith("image/"):
                _check_image_mime_type(mimeType)
                return kosong.message.ImageURLPart(
                    type="image_url",
                    image_url=kosong.message.ImageURLPart.ImageURL(url=str(uri)),
                )
            elif mimeType.startswith("audio/"):
                return kosong.message.AudioURLPart(
                    type="audio_url",
                    audio_url=kosong.message.AudioURLPart.AudioURL(url=str(uri)),
                )
            elif mimeType.startswith("video/"):
                return kosong.message.VideoURLPart(
                    type="video_url",
                    video_url=kosong.message.VideoURLPart.VideoURL(url=str(uri)),
                )
            else:
                raise ValueError(f"Unsupported mime type: {mimeType}")
        case _:
            raise ValueError(f"Unsupported MCP tool result part: {part}")
