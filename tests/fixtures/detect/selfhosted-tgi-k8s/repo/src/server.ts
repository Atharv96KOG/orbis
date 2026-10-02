import OpenAI from "openai";
import express from "express";

const client = new OpenAI(); // reads OPENAI_BASE_URL from the environment
const app = express();
app.use(express.json());

app.post("/complete", async (req, res) => {
  const out = await client.chat.completions.create({
    model: "tgi",
    messages: [{ role: "user", content: req.body.prompt }],
  });
  res.json(out);
});

app.listen(3000);
