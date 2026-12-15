// Suite 32's file. Its password is a secret, so a file that holds one is fetched from Vault and the oci sink must refuse to
// push it. The default lets a file without a password pass.
{
	"password": string | *"" @secret()     // quoted: varTrack reads a @secret field by its quoted name
	...
}
