import { AzureOpenAI } from "openai";

const deployment = process.env.AZURE_OPENAI_DEPLOYMENT ?? "chat";
const client = new AzureOpenAI({
  endpoint: process.env.AZURE_OPENAI_ENDPOINT,
  apiVersion: "2024-10-21",
  deployment,
});

export async function ask(question: string) {
  const completion = await client.chat.completions.create({
    model: deployment,
    messages: [{ role: "user", content: question }],
  });
  return completion.choices[0].message.content;
}
