//! The parts of Python 3.12's argparse that votype's command line uses, with its algorithm (option prefixes,
//! `--opt=value`, `--`, negative numbers, sub-commands that take every later argument), its error texts and its
//! usage/help layout, so usage errors read and exit (2) exactly as the Python package's do.

use std::collections::HashMap;

use crate::py;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Kind {
    /// One value (nargs=None): an option's argument or a positional.
    Store,
    StoreTrue,
    Help,
    Version,
    /// The sub-command positional (nargs=PARSER): the command name and every argument after it.
    Subcommand,
}

pub struct Action {
    pub option_strings: Vec<&'static str>,
    pub dest: &'static str,
    pub kind: Kind,
    pub help: Option<&'static str>,
    pub choices: Option<Vec<&'static str>>,
    pub required: bool,
}

pub struct Subcommand {
    pub name: &'static str,
    pub help: Option<&'static str>,
    pub parser: Parser,
}

pub struct Parser {
    pub prog: String,
    pub description: Option<&'static str>,
    pub version: Option<String>,
    pub actions: Vec<Action>,
    pub subcommands: Vec<Subcommand>,
    pub defaults: Vec<(&'static str, &'static str)>,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Value {
    Str(String),
    Bool(bool),
}

pub type Namespace = HashMap<&'static str, Value>;

/// How parsing ended without a namespace: help or version printed (0), or a usage error (2).
#[derive(Debug)]
pub struct Exit {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

impl Parser {
    pub fn new(prog: impl Into<String>, description: Option<&'static str>) -> Parser {
        let help = Action {
            option_strings: vec!["-h", "--help"],
            dest: "help",
            kind: Kind::Help,
            help: Some("show this help message and exit"),
            choices: None,
            required: false,
        };
        Parser {
            prog: prog.into(),
            description,
            version: None,
            actions: vec![help],
            subcommands: Vec::new(),
            defaults: Vec::new(),
        }
    }

    pub fn option(&mut self, option: &'static str, dest: &'static str, help: &'static str) -> &mut Parser {
        self.actions.push(Action {
            option_strings: vec![option],
            dest,
            kind: Kind::Store,
            help: Some(help),
            choices: None,
            required: false,
        });
        self
    }

    pub fn flag(&mut self, option: &'static str, dest: &'static str, help: &'static str) -> &mut Parser {
        self.actions.push(Action {
            option_strings: vec![option],
            dest,
            kind: Kind::StoreTrue,
            help: Some(help),
            choices: None,
            required: false,
        });
        self
    }

    pub fn version_option(&mut self, version: String) -> &mut Parser {
        self.version = Some(version);
        self.actions.push(Action {
            option_strings: vec!["--version"],
            dest: "version",
            kind: Kind::Version,
            help: Some("show program's version number and exit"),
            choices: None,
            required: false,
        });
        self
    }

    pub fn positional(&mut self, dest: &'static str, help: Option<&'static str>, choices: Option<Vec<&'static str>>)
                      -> &mut Parser {
        self.actions.push(Action { option_strings: vec![], dest, kind: Kind::Store, help, choices, required: true });
        self
    }

    /// add_subparsers(dest=dest, required=True); then `subcommand` adds each one.
    pub fn subcommands(&mut self, dest: &'static str) -> &mut Parser {
        self.actions.push(Action {
            option_strings: vec![],
            dest,
            kind: Kind::Subcommand,
            help: None,
            choices: Some(vec![]),
            required: true,
        });
        self
    }

    pub fn subcommand(&mut self, name: &'static str, help: Option<&'static str>, parser: Parser) -> &mut Parser {
        let mut parser = parser;
        parser.rename(format!("{} {}", self.prog, name));
        let action = self.actions.iter_mut().find(|a| a.kind == Kind::Subcommand).expect("subcommands() first");
        action.choices.as_mut().expect("subcommand choices").push(name);
        self.subcommands.push(Subcommand { name, help, parser });
        self
    }

    /// A sub-command's prog is its parent's prog and its name, also for the sub-commands below it.
    fn rename(&mut self, prog: String) {
        self.prog = prog;
        for sub in &mut self.subcommands {
            sub.parser.rename(format!("{} {}", self.prog, sub.name));
        }
    }

    /// The parser of a sub-command, to add its own arguments.
    pub fn sub(prog_name: &'static str) -> Parser {
        Parser::new(prog_name, None)
    }

    pub fn set_default(&mut self, dest: &'static str, value: &'static str) -> &mut Parser {
        self.defaults.push((dest, value));
        self
    }

    // --- parsing ------------------------------------------------------------------------------------------

    pub fn parse_args(&self, args: &[String]) -> Result<Namespace, Exit> {
        let (namespace, extras) = self.parse_known_args(args)?;
        if !extras.is_empty() {
            return Err(self.error(&format!("unrecognized arguments: {}", extras.join(" "))));
        }
        Ok(namespace)
    }

    fn parse_known_args(&self, args: &[String]) -> Result<(Namespace, Vec<String>), Exit> {
        let mut namespace = Namespace::new();
        for (dest, value) in &self.defaults {
            namespace.insert(dest, Value::Str((*value).to_string()));
        }
        for action in &self.actions {
            if action.kind == Kind::StoreTrue {
                namespace.insert(action.dest, Value::Bool(false));
            }
        }
        let mut extras = Vec::new();
        match self.parse_inner(args, &mut namespace, &mut extras) {
            Ok(()) => Ok((namespace, extras)),
            Err(Failure::Exit(exit)) => Err(exit),
            Err(Failure::Argument(message)) => Err(self.error(&message)),
        }
    }

    fn option_strings(&self) -> Vec<(&'static str, usize)> {
        self.actions
            .iter()
            .enumerate()
            .flat_map(|(index, action)| action.option_strings.iter().map(move |s| (*s, index)))
            .collect()
    }

    fn find_option(&self, text: &str) -> Option<usize> {
        self.option_strings().into_iter().find(|(s, _)| *s == text).map(|(_, index)| index)
    }

    /// _parse_optional: None = a positional; Some(tuple) = an option (action None: unknown here).
    fn parse_optional(&self, arg: &str) -> Result<Option<OptionTuple>, Exit> {
        if arg.is_empty() || !arg.starts_with('-') {
            return Ok(None);
        }
        if let Some(index) = self.find_option(arg) {
            return Ok(Some(OptionTuple { action: Some(index), option: arg.to_string(), sep: None, explicit: None }));
        }
        if arg.chars().count() == 1 {
            return Ok(None);
        }
        if let Some((option, explicit)) = arg.split_once('=') {
            if let Some(index) = self.find_option(option) {
                return Ok(Some(OptionTuple {
                    action: Some(index),
                    option: option.to_string(),
                    sep: Some("=".to_string()),
                    explicit: Some(explicit.to_string()),
                }));
            }
        }
        let tuples = self.option_tuples(arg);
        if tuples.len() > 1 {
            let options: Vec<&str> = tuples.iter().map(|t| t.option.as_str()).collect();
            return Err(self.error(&format!("ambiguous option: {arg} could match {}", options.join(", "))));
        }
        if let Some(tuple) = tuples.into_iter().next() {
            return Ok(Some(tuple));
        }
        if is_negative_number(arg) || arg.contains(' ') {
            return Ok(None);
        }
        Ok(Some(OptionTuple { action: None, option: arg.to_string(), sep: None, explicit: None }))
    }

    fn option_tuples(&self, arg: &str) -> Vec<OptionTuple> {
        let mut result = Vec::new();
        let second = arg.chars().nth(1);
        if second == Some('-') {
            let (prefix, sep, explicit) = match arg.split_once('=') {
                Some((prefix, explicit)) => (prefix, Some("=".to_string()), Some(explicit.to_string())),
                None => (arg, None, None),
            };
            for (option, index) in self.option_strings() {
                if option.starts_with(prefix) {
                    result.push(OptionTuple {
                        action: Some(index),
                        option: option.to_string(),
                        sep: sep.clone(),
                        explicit: explicit.clone(),
                    });
                }
            }
        } else {
            let split = arg.char_indices().nth(2).map_or(arg.len(), |(at, _)| at);
            let (short, short_explicit) = arg.split_at(split);
            for (option, index) in self.option_strings() {
                if option == short {
                    result.push(OptionTuple {
                        action: Some(index),
                        option: option.to_string(),
                        sep: Some(String::new()),
                        explicit: Some(short_explicit.to_string()),
                    });
                } else if option.starts_with(arg) {
                    result.push(OptionTuple { action: Some(index), option: option.to_string(), sep: None, explicit: None });
                }
            }
        }
        result
    }

    fn parse_inner(&self, args: &[String], namespace: &mut Namespace, extras: &mut Vec<String>)
                   -> Result<(), Failure> {
        // the pattern: 'O' an option, 'A' an argument, '-' the first "--" (everything after it is 'A')
        let mut options: HashMap<usize, OptionTuple> = HashMap::new();
        let mut pattern = Vec::with_capacity(args.len());
        let mut after_dashes = false;
        for (index, arg) in args.iter().enumerate() {
            if after_dashes {
                pattern.push(b'A');
            } else if arg == "--" {
                pattern.push(b'-');
                after_dashes = true;
            } else {
                match self.parse_optional(arg).map_err(Failure::Exit)? {
                    None => pattern.push(b'A'),
                    Some(tuple) => {
                        options.insert(index, tuple);
                        pattern.push(b'O');
                    }
                }
            }
        }
        let mut state = State { seen: vec![false; self.actions.len()], positionals: self.positional_indices() };
        let max_option = options.keys().copied().max();
        let mut start = 0usize;
        if let Some(max_option) = max_option {
            while start <= max_option {
                let next_option = *options.keys().filter(|&&i| i >= start).min().expect("an option at or after start");
                if start != next_option {
                    let end = self.consume_positionals(start, args, &pattern, &mut state, namespace, extras)?;
                    if end > start {
                        start = end;
                        continue;
                    }
                    start = end;
                }
                if !options.contains_key(&start) {
                    extras.extend(args[start..next_option].iter().cloned());
                    start = next_option;
                }
                start = self.consume_optional(start, args, &pattern, &options, &mut state, namespace, extras)?;
            }
        }
        let stop = self.consume_positionals(start, args, &pattern, &mut state, namespace, extras)?;
        extras.extend(args[stop..].iter().cloned());
        let missing: Vec<String> = self
            .actions
            .iter()
            .enumerate()
            .filter(|(index, action)| action.required && !state.seen[*index])
            .map(|(_, action)| action_name(action))
            .collect();
        if !missing.is_empty() {
            return Err(Failure::Exit(self.error(&format!(
                "the following arguments are required: {}", missing.join(", ")))));
        }
        Ok(())
    }

    fn positional_indices(&self) -> Vec<usize> {
        (0..self.actions.len()).filter(|&i| self.actions[i].option_strings.is_empty()).collect()
    }

    #[allow(clippy::too_many_arguments)]
    fn consume_optional(&self, start: usize, args: &[String], pattern: &[u8], options: &HashMap<usize, OptionTuple>,
                        state: &mut State, namespace: &mut Namespace, extras: &mut Vec<String>)
                        -> Result<usize, Failure> {
        let tuple = options[&start].clone();
        let (mut action, mut option, mut sep, mut explicit) = (tuple.action, tuple.option, tuple.sep, tuple.explicit);
        let mut taken: Vec<(usize, Vec<String>)> = Vec::new();
        let stop;
        loop {
            let Some(index) = action else {
                extras.push(args[start].clone());
                return Ok(start + 1);
            };
            let takes_value = self.actions[index].kind == Kind::Store;
            if let Some(text) = explicit.clone() {
                let second_is_dash = option.chars().nth(1) == Some('-');
                if !takes_value && !second_is_dash && !text.is_empty() {
                    if sep.as_deref().is_some_and(|s| !s.is_empty()) || text.starts_with('-') {
                        return Err(Failure::Argument(self.argument_error(
                            index, &format!("ignored explicit argument {}", py::repr(&text)))));
                    }
                    taken.push((index, vec![]));
                    let first = text.chars().next().expect("non-empty");
                    option = format!("-{first}");
                    let rest = &text[first.len_utf8()..];
                    match self.find_option(&option) {
                        Some(next) => {
                            action = Some(next);
                            if rest.is_empty() {
                                sep = None;
                                explicit = None;
                            } else if let Some(value) = rest.strip_prefix('=') {
                                sep = Some("=".to_string());
                                explicit = Some(value.to_string());
                            } else {
                                sep = Some(String::new());
                                explicit = Some(rest.to_string());
                            }
                        }
                        None => {
                            extras.push(format!("-{text}"));
                            stop = start + 1;
                            break;
                        }
                    }
                } else if takes_value {
                    taken.push((index, vec![text]));
                    stop = start + 1;
                    break;
                } else {
                    return Err(Failure::Argument(self.argument_error(
                        index, &format!("ignored explicit argument {}", py::repr(&text)))));
                }
            } else {
                let next = start + 1;
                let count = if takes_value {
                    if pattern.get(next) == Some(&b'A') {
                        1
                    } else {
                        return Err(Failure::Argument(self.argument_error(index, "expected one argument")));
                    }
                } else {
                    0
                };
                taken.push((index, args[next..next + count].to_vec()));
                stop = next + count;
                break;
            }
        }
        for (index, values) in taken {
            self.take_action(index, values, state, namespace, extras)?;
        }
        Ok(stop)
    }

    fn consume_positionals(&self, start: usize, args: &[String], pattern: &[u8], state: &mut State,
                           namespace: &mut Namespace, extras: &mut Vec<String>) -> Result<usize, Failure> {
        let counts = self.match_positionals(&state.positionals, &pattern[start..]);
        let mut at = start;
        let matched: Vec<usize> = state.positionals.iter().take(counts.len()).copied().collect();
        for (index, count) in matched.iter().zip(&counts) {
            let values = args[at..at + count].to_vec();
            at += count;
            self.take_action(*index, values, state, namespace, extras)?;
        }
        state.positionals.drain(..counts.len());
        Ok(at)
    }

    /// _match_arguments_partial: the argument counts of as many positionals as match, from the first.
    fn match_positionals(&self, positionals: &[usize], pattern: &[u8]) -> Vec<usize> {
        for take in (1..=positionals.len()).rev() {
            let groups: Vec<&[Atom]> = positionals[..take]
                .iter()
                .map(|&i| if self.actions[i].kind == Kind::Subcommand { PARSER_ATOMS } else { ONE_ATOMS })
                .collect();
            if let Some(lengths) = match_groups(&groups, pattern, 0) {
                return lengths;
            }
        }
        Vec::new()
    }

    fn take_action(&self, index: usize, mut values: Vec<String>, state: &mut State, namespace: &mut Namespace,
                   extras: &mut Vec<String>) -> Result<(), Failure> {
        state.seen[index] = true;
        let action = &self.actions[index];
        if action.option_strings.is_empty() && action.kind != Kind::Subcommand {
            if let Some(at) = values.iter().position(|v| v == "--") {
                values.remove(at);
            }
        }
        if let Some(choices) = &action.choices {
            if let Some(first) = values.first() {
                if !choices.contains(&first.as_str()) {
                    let listed: Vec<String> = choices.iter().map(|c| py::repr(c)).collect();
                    return Err(Failure::Argument(self.argument_error(index, &format!(
                        "invalid choice: {} (choose from {})", py::repr(first), listed.join(", ")))));
                }
            }
        }
        match action.kind {
            Kind::Store => {
                namespace.insert(action.dest, Value::Str(values.into_iter().next().unwrap_or_default()));
            }
            Kind::StoreTrue => {
                namespace.insert(action.dest, Value::Bool(true));
            }
            Kind::Help => return Err(Failure::Exit(Exit { code: 0, stdout: self.format_help(), stderr: String::new() })),
            Kind::Version => {
                let text = self.version.clone().unwrap_or_default();
                let width = terminal_width();
                let filled = fill(&text, width.max(11), "");
                return Err(Failure::Exit(Exit { code: 0, stdout: format!("{filled}\n"), stderr: String::new() }));
            }
            Kind::Subcommand => {
                let name = values[0].clone();
                namespace.insert(action.dest, Value::Str(name.clone()));
                let sub = self.subcommands.iter().find(|s| s.name == name).expect("checked against the choices");
                let (subnamespace, sub_extras) = sub.parser.parse_known_args(&values[1..]).map_err(Failure::Exit)?;
                namespace.extend(subnamespace);
                extras.extend(sub_extras);
            }
        }
        Ok(())
    }

    fn argument_error(&self, index: usize, message: &str) -> String {
        format!("argument {}: {message}", action_name(&self.actions[index]))
    }

    /// parser.error(message): the usage and "prog: error: message" on stderr, exit 2.
    pub fn error(&self, message: &str) -> Exit {
        Exit { code: 2, stdout: String::new(), stderr: format!("{}{}: error: {message}\n", self.format_usage(), self.prog) }
    }

    // --- usage and help -----------------------------------------------------------------------------------

    fn optional_part(action: &Action) -> String {
        match action.kind {
            Kind::Store => format!("{} {}", action.option_strings[0], action.dest.to_uppercase()),
            _ => action.option_strings[0].to_string(),
        }
    }

    fn metavar(action: &Action) -> String {
        match &action.choices {
            Some(choices) => format!("{{{}}}", choices.join(",")),
            None => action.dest.to_string(),
        }
    }

    fn positional_usage(action: &Action) -> String {
        if action.kind == Kind::Subcommand { format!("{} ...", Self::metavar(action)) } else { Self::metavar(action) }
    }

    fn usage_text(&self, width: usize) -> String {
        let prefix = "usage: ";
        let optionals: Vec<String> = self
            .actions
            .iter()
            .filter(|a| !a.option_strings.is_empty())
            .map(|a| format!("[{}]", Self::optional_part(a)))
            .collect();
        let positionals: Vec<String> = self
            .actions
            .iter()
            .filter(|a| a.option_strings.is_empty())
            .map(Self::positional_usage)
            .collect();
        let action_usage = optionals.iter().chain(&positionals).cloned().collect::<Vec<_>>().join(" ");
        let usage = [self.prog.clone(), action_usage].into_iter().filter(|s| !s.is_empty()).collect::<Vec<_>>().join(" ");
        let text_width = width;
        if prefix.len() + usage.chars().count() <= text_width {
            return format!("{prefix}{usage}\n");
        }
        let opt_parts = optionals;
        let pos_parts: Vec<String> = positionals.iter().flat_map(|p| p.split(' ').map(String::from)).collect();
        let get_lines = |parts: &[String], indent: &str, with_prefix: bool| -> Vec<String> {
            let mut lines = Vec::new();
            let mut line: Vec<&str> = Vec::new();
            let mut line_len = if with_prefix { prefix.len() as isize - 1 } else { indent.len() as isize - 1 };
            for part in parts {
                if line_len + 1 + part.chars().count() as isize > text_width as isize && !line.is_empty() {
                    lines.push(format!("{indent}{}", line.join(" ")));
                    line.clear();
                    line_len = indent.len() as isize - 1;
                }
                line.push(part);
                line_len += part.chars().count() as isize + 1;
            }
            if !line.is_empty() {
                lines.push(format!("{indent}{}", line.join(" ")));
            }
            if with_prefix {
                lines[0] = lines[0][indent.len()..].to_string();
            }
            lines
        };
        let prog = self.prog.clone();
        let lines = if (prefix.len() + prog.chars().count()) as f64 <= 0.75 * text_width as f64 {
            let indent = " ".repeat(prefix.len() + prog.chars().count() + 1);
            if !opt_parts.is_empty() {
                let mut first = vec![prog.clone()];
                first.extend(opt_parts.iter().cloned());
                let mut lines = get_lines(&first, &indent, true);
                lines.extend(get_lines(&pos_parts, &indent, false));
                lines
            } else if !pos_parts.is_empty() {
                let mut first = vec![prog.clone()];
                first.extend(pos_parts.iter().cloned());
                get_lines(&first, &indent, true)
            } else {
                vec![prog.clone()]
            }
        } else {
            let indent = " ".repeat(prefix.len());
            let all: Vec<String> = opt_parts.iter().chain(&pos_parts).cloned().collect();
            let mut lines = get_lines(&all, &indent, false);
            if lines.len() > 1 {
                lines = get_lines(&opt_parts, &indent, false);
                lines.extend(get_lines(&pos_parts, &indent, false));
            }
            let mut with_prog = vec![prog.clone()];
            with_prog.extend(lines);
            with_prog
        };
        format!("{prefix}{}\n", lines.join("\n"))
    }

    pub fn format_usage(&self) -> String {
        self.usage_text(terminal_width())
    }

    fn invocation(action: &Action) -> String {
        if action.option_strings.is_empty() {
            Self::metavar(action)
        } else if action.kind == Kind::Store {
            action.option_strings.iter().map(|s| format!("{s} {}", action.dest.to_uppercase())).collect::<Vec<_>>().join(", ")
        } else {
            action.option_strings.join(", ")
        }
    }

    pub fn format_help(&self) -> String {
        let width = terminal_width();
        let max_help_position = 24usize.min(width.saturating_sub(20).max(4));
        let mut max_length = 0usize;
        for action in &self.actions {
            let mut length = Self::invocation(action).chars().count();
            if action.kind == Kind::Subcommand {
                for sub in self.subcommands.iter().filter(|s| s.help.is_some()) {
                    length = length.max(sub.name.chars().count());
                }
            }
            max_length = max_length.max(length + 2);
        }
        let help_position = (max_length + 2).min(max_help_position);
        let format_action = |indent: usize, invocation: &str, help: Option<&str>| -> String {
            let help_width = width.saturating_sub(help_position).max(11);
            let action_width = help_position.saturating_sub(indent + 2);
            let pad = " ".repeat(indent);
            let Some(help) = help else {
                return format!("{pad}{invocation}\n");
            };
            let (mut out, first_indent) = if invocation.chars().count() <= action_width {
                (format!("{pad}{invocation:<action_width$}  "), 0)
            } else {
                (format!("{pad}{invocation}\n"), help_position)
            };
            let lines = wrap(help, help_width);
            if let Some((first, rest)) = lines.split_first() {
                out.push_str(&format!("{}{first}\n", " ".repeat(first_indent)));
                for line in rest {
                    out.push_str(&format!("{}{line}\n", " ".repeat(help_position)));
                }
            } else if !out.ends_with('\n') {
                out.push('\n');
            }
            out
        };
        let section = |title: &str, actions: Vec<&Action>| -> String {
            if actions.is_empty() {
                return String::new();
            }
            let mut body = String::new();
            for action in actions {
                body.push_str(&format_action(2, &Self::invocation(action), action.help));
                if action.kind == Kind::Subcommand {
                    for sub in self.subcommands.iter().filter(|s| s.help.is_some()) {
                        body.push_str(&format_action(4, sub.name, sub.help));
                    }
                }
            }
            format!("\n{title}:\n{body}\n")
        };
        let mut help = format!("{}\n", self.usage_text(width));
        if let Some(description) = self.description {
            help.push_str(&format!("{}\n\n", fill(description, width.max(11), "")));
        }
        help.push_str(&section("positional arguments",
                               self.actions.iter().filter(|a| a.option_strings.is_empty()).collect()));
        help.push_str(&section("options", self.actions.iter().filter(|a| !a.option_strings.is_empty()).collect()));
        while help.contains("\n\n\n") {
            help = help.replace("\n\n\n", "\n\n");
        }
        format!("{}\n", help.trim_matches('\n'))
    }
}

#[derive(Clone, Debug)]
struct OptionTuple {
    action: Option<usize>,
    option: String,
    sep: Option<String>,
    explicit: Option<String>,
}

struct State {
    seen: Vec<bool>,
    positionals: Vec<usize>,
}

enum Failure {
    /// Help, version, or an error the parser already formatted.
    Exit(Exit),
    /// An ArgumentError: the parser that raised it formats it with its own usage.
    Argument(String),
}

fn action_name(action: &Action) -> String {
    if !action.option_strings.is_empty() { action.option_strings.join("/") } else { action.dest.to_string() }
}

/// _negative_number_matcher: ^-\d+$|^-\d*\.\d+$ (\d: any Unicode decimal digit; $ also before a final "\n").
fn is_negative_number(arg: &str) -> bool {
    let text = arg.strip_suffix('\n').unwrap_or(arg);
    let Some(body) = text.strip_prefix('-') else { return false };
    let digit = |c: char| py::decimal_value(c).is_some();
    match body.split_once('.') {
        None => !body.is_empty() && body.chars().all(digit),
        Some((whole, fraction)) => whole.chars().all(digit) && !fraction.is_empty() && fraction.chars().all(digit),
    }
}

#[derive(Clone, Copy)]
enum Atom {
    One(u8),
    Star(&'static [u8]),
}

/// '-*A-*' (nargs=None) and '-*A[-AO]*' (nargs=PARSER).
const ONE_ATOMS: &[Atom] = &[Atom::Star(b"-"), Atom::One(b'A'), Atom::Star(b"-")];
const PARSER_ATOMS: &[Atom] = &[Atom::Star(b"-"), Atom::One(b'A'), Atom::Star(b"-AO")];

/// re.match of the concatenated groups (greedy, backtracking): each group's length.
fn match_groups(groups: &[&[Atom]], text: &[u8], at: usize) -> Option<Vec<usize>> {
    let Some((first, rest)) = groups.split_first() else { return Some(Vec::new()) };
    for end in match_atoms(first, text, at) {
        if let Some(mut lengths) = match_groups(rest, text, end) {
            lengths.insert(0, end - at);
            return Some(lengths);
        }
    }
    None
}

/// Every end position the atoms can reach from `at`, greediest first.
fn match_atoms(atoms: &[Atom], text: &[u8], at: usize) -> Vec<usize> {
    let Some((first, rest)) = atoms.split_first() else { return vec![at] };
    match first {
        Atom::One(c) => {
            if text.get(at) == Some(c) { match_atoms(rest, text, at + 1) } else { vec![] }
        }
        Atom::Star(set) => {
            let mut most = at;
            while most < text.len() && set.contains(&text[most]) {
                most += 1;
            }
            (at..=most).rev().flat_map(|end| match_atoms(rest, text, end)).collect()
        }
    }
}

/// shutil.get_terminal_size().columns - 2: $COLUMNS, else the terminal on stdout, else 80.
pub fn terminal_width() -> usize {
    let from_env = std::env::var("COLUMNS").ok().and_then(|v| v.trim().parse::<i64>().ok()).unwrap_or(0);
    let columns = if from_env > 0 {
        from_env as usize
    } else {
        // SAFETY: TIOCGWINSZ fills a winsize struct; a failure leaves it zeroed.
        let mut size: libc::winsize = unsafe { std::mem::zeroed() };
        let ok = unsafe { libc::ioctl(1, libc::TIOCGWINSZ, &mut size) } == 0;
        if ok && size.ws_col > 0 { size.ws_col as usize } else { 80 }
    };
    columns.saturating_sub(2)
}

/// textwrap.wrap after argparse collapses whitespace (words are only broken at spaces, or when too long).
fn wrap(text: &str, width: usize) -> Vec<String> {
    let words: Vec<&str> = text.split_ascii_whitespace().collect();
    let mut lines = Vec::new();
    let mut line = String::new();
    for word in words {
        let mut word = word.to_string();
        loop {
            let needed = if line.is_empty() { word.chars().count() } else { line.chars().count() + 1 + word.chars().count() };
            if needed <= width {
                if !line.is_empty() {
                    line.push(' ');
                }
                line.push_str(&word);
                break;
            }
            if !line.is_empty() {
                lines.push(std::mem::take(&mut line));
                continue;
            }
            let cut = word.char_indices().nth(width.max(1)).map_or(word.len(), |(at, _)| at);
            lines.push(word[..cut].to_string());
            word = word[cut..].to_string();
            if word.is_empty() {
                break;
            }
        }
    }
    if !line.is_empty() {
        lines.push(line);
    }
    lines
}

fn fill(text: &str, width: usize, indent: &str) -> String {
    wrap(text, width.saturating_sub(indent.len())).iter().map(|l| format!("{indent}{l}")).collect::<Vec<_>>().join("\n")
}
