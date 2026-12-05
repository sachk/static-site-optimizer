// SPDX-License-Identifier: GPL-3.0-only
// Reusable RFC 9110 Accept-Encoding negotiation and weak ETag matching for Fastly Compute.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Encoding {
    Zstd,
    Br,
    Gzip,
    Identity,
}

fn quality(value: &str) -> Option<u16> {
    let (whole, fraction) = value.split_once('.').unwrap_or((value, ""));
    if !matches!(whole, "0" | "1")
        || fraction.len() > 3
        || !fraction.bytes().all(|b| b.is_ascii_digit())
        || (whole == "1" && fraction.bytes().any(|b| b != b'0'))
    {
        return None;
    }
    if whole == "1" {
        return Some(1000);
    }
    let mut result = 0;
    let mut place = 100;
    for digit in fraction.bytes() {
        result += u16::from(digit - b'0') * place;
        place /= 10;
    }
    Some(result)
}

// Accept repeated field lines without joining/allocating. Duplicate codings take
// the most restrictive value, so an explicit refusal is never overridden.
pub fn negotiate_with<'a>(
    headers: impl Iterator<Item = &'a str>,
    preference: &[Encoding],
) -> Option<Encoding> {
    let mut values: [Option<u16>; 5] = [None; 5];
    for header in headers {
        for item in header.split(',') {
            let mut parts = item.split(';');
            let coding = parts.next().unwrap_or("").trim();
            let Some(index) = ["zstd", "br", "gzip", "identity", "*"]
                .iter()
                .position(|name| coding.eq_ignore_ascii_case(name))
            else {
                continue;
            };
            let mut q = 1000;
            if let Some(parameter) = parts.next() {
                q = parameter
                    .trim()
                    .split_once('=')
                    .filter(|(name, _)| name.trim().eq_ignore_ascii_case("q"))
                    .and_then(|(_, value)| quality(value.trim()))
                    .unwrap_or(0);
                if parts.next().is_some() {
                    q = 0;
                }
            }
            values[index] = Some(values[index].map_or(q, |previous| previous.min(q)));
        }
    }
    let wildcard = values[4].unwrap_or(0);
    let score_for = |enc: Encoding| match enc {
        Encoding::Zstd => values[0].unwrap_or(wildcard),
        Encoding::Br => values[1].unwrap_or(wildcard),
        Encoding::Gzip => values[2].unwrap_or(wildcard),
        Encoding::Identity => values[3].unwrap_or(if values[4] == Some(0) { 0 } else { 1000 }),
    };
    let mut best = None;
    let mut best_quality = 0;
    for &encoding in preference {
        let q = score_for(encoding);
        if q > best_quality {
            best = Some(encoding);
            best_quality = q;
        }
    }
    best
}

pub fn negotiate<'a>(headers: impl Iterator<Item = &'a str>) -> Option<Encoding> {
    negotiate_with(headers, &[Encoding::Zstd, Encoding::Br, Encoding::Gzip, Encoding::Identity])
}

pub fn not_modified(header: &str, etag: &str) -> bool {
    let mut remaining = header.trim();
    if remaining == "*" {
        return true;
    }
    let mut matches = false;
    while !remaining.is_empty() {
        if let Some(rest) = remaining.strip_prefix(',') {
            remaining = rest.trim_start();
            continue;
        }
        let tag = remaining.strip_prefix("W/").unwrap_or(remaining);
        let Some(opaque) = tag.strip_prefix('"') else {
            return false;
        };
        let Some(end) = opaque.find('"') else {
            return false;
        };
        if !opaque[..end]
            .bytes()
            .all(|b| b == 0x21 || (0x23..=0x7e).contains(&b) || b >= 0x80)
        {
            return false;
        }
        matches |= &tag[..end + 2] == etag;
        remaining = tag[end + 2..].trim_start();
        if !remaining.is_empty() && !remaining.starts_with(',') {
            return false;
        }
    }
    matches
}

#[cfg(test)]
mod tests {
    use super::{negotiate, not_modified, Encoding::*};

    #[test]
    fn negotiation_respects_refusals_preferences_and_identity() {
        for (header, expected) in [
            ("", Some(Identity)),
            ("gzip, br", Some(Br)),
            ("gzip, br, zstd", Some(Zstd)),
            ("zstd;q=0, gzip, br", Some(Br)),
            ("br;q=0, gzip", Some(Gzip)),
            ("br;q=0.5, gzip;q=0.8, identity;q=0.1", Some(Gzip)),
            ("*;q=0", None),
            ("*;q=0, identity;q=0.3", Some(Identity)),
            ("*;q=1, zstd;q=0, br;q=0", Some(Gzip)),
            ("zstd, identity;q=0", Some(Zstd)),
            ("gzip;q=0.5", Some(Identity)),
            ("br;q=0, br;q=1, identity;q=0", None),
            ("br;q=1.001, identity;q=0", None),
            ("br;q=0.001, identity;q=0", Some(Br)),
        ] {
            assert_eq!(negotiate(std::iter::once(header)), expected, "{header}");
        }
        assert_eq!(negotiate(std::iter::empty()), Some(Identity));
        assert_eq!(negotiate(["br;q=0", "gzip"].into_iter()), Some(Gzip));
    }

    #[test]
    fn validators_use_weak_comparison_without_splitting_quoted_commas() {
        assert!(not_modified("W/\"old\", W/\"current\"", "\"current\""));
        assert!(not_modified("*", "\"current\""));
        assert!(not_modified("\"comma,tag\", \"current\"", "\"current\""));
        assert!(!not_modified("\"old\"", "\"current\""));
        assert!(!not_modified("\"current\"junk", "\"current\""));
        assert!(!not_modified("\"current\", \"unterminated", "\"current\""));
    }
}
