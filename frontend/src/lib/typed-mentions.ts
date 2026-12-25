/** A mention in the composer's storage format. */
const MENTION = '<@[^|>]+\\|[^>]+>'

const normalize = (name: string) => name.replace(/\s+/g, ' ').toLowerCase()

/**
 * Turns each `@` followed by an agent's full name into that agent's mention.
 *
 * The longest of `knownNames` wins. A name that no mentionable agent has, or
 * that two of them share, stays text: a shorter name inside it would be
 * another agent.
 */
export function resolveTypedMentions(
  message: string,
  knownNames: string[],
  mentionable: { id: string; name: string }[],
): string {
  // Every reader of the format takes a stray `<@` as the start of the next mention.
  if (/<@(?![^|>]+\|[^>]+>)/.test(message)) return message
  const names = knownNames.filter(Boolean)
    .sort((a, b) => b.length - a.length)
    .map(name => name.replace(/[\\^$.*+?()[\]{}|/]/g, '\\$&').replace(/\s+/g, '[^\\S\\n]+'))
  if (names.length === 0) return message
  // An @ after a word character or slash is an address. No name ends before a
  // Latin letter or digit. The second group marks an unclear end, which leaves
  // the text alone: another @, a hyphen, dot or slash that goes on with a word
  // (`One-off`), or more letters of a script without spaces, such as Chinese.
  const pattern = new RegExp(
    `${MENTION}|(?<![\\w/\\p{Script=Latin}])@(${names.join('|')})(?![\\p{Script=Latin}\\p{M}\\p{N}_])`
      + '(?:((?=@|[-./][\\p{L}\\p{N}_])|(?<=\\p{L})(?<!\\p{Script=Latin})(?=\\p{L}))|)',
    'giu',
  )
  return message.replace(pattern, (match, name?: string, unclearEnd?: string) => {
    if (!name || unclearEnd !== undefined) return match
    const named = mentionable.filter(agent => normalize(agent.name) === normalize(name))
    return named.length === 1 ? `<@${named[0].id}|${named[0].name}>` : match
  })
}
