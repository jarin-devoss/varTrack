// Suite 28's file. Its password is a secret, so a file that holds one is fetched from Vault and the git sink must refuse to
// commit it. The default lets a file without a password pass.
{
	"password": string | *"" @secret()     // quoted: varTrack reads a @secret field by its quoted name
	...
}
