import { streamText, generateObject } from "ai";
export async function POST(req: Request) {
  const result = streamText({ model: openai("gpt-4o"), messages, tools: { weather }, maxSteps: 5 });
  return result.toDataStreamResponse();
}
export async function job() {
  const { object } = await generateObject({ model: openai("gpt-4o-mini"), schema: z.object({}), prompt });
}
