export type DescriptionBlock = { kind: "heading" | "paragraph" | "bullet"; text: string };

// Presentation only: keep every source word; never infer requirements or rewrite copy.
const headings = ["Job Details", "Role Description", "Who We Are:", "How you will make an impact:", "What we are looking for:", "Nice to have:", "Why You'll Love Working Here:", "We're Remote-First:", "About Us:", "Equal Opportunity Employer:", "THE ROLE", "In this role, you will:", "WE’RE LOOKING FOR", "WE'RE LOOKING FOR", "INTERVIEW PROCESS", "HIRING LOCATIONS", "BENEFITS", "ABOUT FORM3", "OUR DEI&B COMMITMENT", "Key Responsibilities:", "Responsibilities:", "Requirements:", "Qualifications:", "What you'll do:", "What we offer:"];
const escape = (value: string) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const headingPattern = new RegExp(`(^|\\s)(${headings.map(escape).join("|")})(?=\\s|$)`, "g");
const headingNames = new Set(headings);

export function descriptionBlocks(source: string): DescriptionBlock[] {
  // Existing newlines take precedence. Flattened legacy copies get conservative
  // heading boundaries and sentence-based paragraphs, without changing stored data.
  const text = source.replace(/\r\n?/g, "\n");
  const lines = text.includes("\n") ? text.split(/\n+/) : text.replace(headingPattern, "$1\n$2\n").split(/\n+/);
  const blocks: DescriptionBlock[] = [];
  for (const line of lines) {
    const value = line.trim();
    if (!value) continue;
    if (headingNames.has(value) || (value.length < 85 && /^[\p{Lu}\d\s&’'/:–-]+$/u.test(value) && /\p{Lu}/u.test(value))) {
      blocks.push({kind: "heading", text: value});
    } else if (/^[•●▪*-]\s+/.test(value)) {
      blocks.push({kind: "bullet", text: value});
    } else {
      let paragraph = "";
      for (const {segment} of new Intl.Segmenter("en-GB", {granularity: "sentence"}).segment(value)) {
        if (paragraph && paragraph.length + segment.length > 480) {
          blocks.push({kind: "paragraph", text: paragraph.trim()});
          paragraph = "";
        }
        paragraph += segment;
      }
      if (paragraph.trim()) blocks.push({kind: "paragraph", text: paragraph.trim()});
    }
  }
  return blocks;
}
