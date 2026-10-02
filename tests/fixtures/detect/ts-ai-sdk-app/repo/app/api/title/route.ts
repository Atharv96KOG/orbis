import { generateText } from "ai";
import { anthropic } from "@ai-sdk/anthropic";

const TITLE_MODEL = "claude-3-5-haiku-latest";

export async function POST(req: Request) {
  const { text } = await req.json();
  const { text: title } = await generateText({ model: anthropic(TITLE_MODEL), prompt: `Title for: ${text}` });
  return Response.json({ title });
}
